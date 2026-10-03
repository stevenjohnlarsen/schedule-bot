from __future__ import annotations

import csv
import io
import logging
import os
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

import db
from utils import build_missing_rsvps_embed

log = logging.getLogger(__name__)

_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
_GID_RE = re.compile(r"[#&?]gid=(\d+)")
# "TRUE" is what a ticked checkbox exports as.
_IGNORE_VALUES = {"yes", "y", "true"}


class RosterError(Exception):
    """Raised with a user-facing message when the roster sheet can't be loaded."""


def _csv_export_url(url: str) -> str:
    # Accept a normal "share" / browser URL and turn it into the CSV export
    # endpoint, keeping the tab (gid) if the URL points at a specific one.
    sheet_id = _SHEET_ID_RE.search(url)
    if not sheet_id:
        return url
    export = f"https://docs.google.com/spreadsheets/d/{sheet_id.group(1)}/export?format=csv"
    gid = _GID_RE.search(url)
    if gid:
        export += f"&gid={gid.group(1)}"
    return export


def parse_roster(text: str) -> tuple[list[dict], int]:
    """Returns (members, skipped_row_count). Only Name, Position group, Leader, Discord ID and Ignore are read."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise RosterError("The roster sheet is empty.")

    header = [h.strip().lower() for h in rows[0]]

    def column(*names: str) -> int | None:
        return next((header.index(n) for n in names if n in header), None)

    name_col = column("name")
    id_col = column("discord id")
    leader_col = column("leader assigned", "leader")
    position_col = column("position group", "position")
    ignore_col = column("ignore")
    if name_col is None or id_col is None:
        raise RosterError("The roster sheet needs `Name` and `Discord ID` columns in its first row.")

    members: dict[str, dict] = {}
    skipped = 0
    for row in rows[1:]:
        cells = [c.strip() for c in row]
        if not any(cells):
            continue

        def cell(idx: int | None) -> str:
            return cells[idx] if idx is not None and idx < len(cells) else ""

        # Rows flagged Ignore (e.g. players on another team) aren't skipped-with-warning, just left out.
        if cell(ignore_col).lower() in _IGNORE_VALUES:
            continue

        user_id = cell(id_col)
        if not user_id.isdigit():
            skipped += 1
            continue
        members[user_id] = {
            "user_id": user_id,
            "name": cell(name_col) or user_id,
            "leader": cell(leader_col) or "Unassigned",
            "position": cell(position_col),
        }
    return list(members.values()), skipped


async def fetch_roster(sheet_url: str) -> tuple[list[dict], int]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(_csv_export_url(sheet_url)) as resp:
                # A sheet that isn't link-shared redirects to a Google sign-in page.
                if resp.status != 200 or resp.content_type != "text/csv":
                    raise RosterError(
                        "Couldn't download the roster sheet. Make sure it's shared as "
                        "**Anyone with the link → Viewer**."
                    )
                text = await resp.text(encoding="utf-8")
    except aiohttp.ClientError as e:
        log.warning("Failed to fetch roster sheet: %s", e)
        raise RosterError("Couldn't reach Google Sheets. Please try again.") from e
    return parse_roster(text)


class Roster(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        con = interaction.client.con
        guild_id = str(interaction.guild_id)
        tz = ZoneInfo(db.get_guild_timezone(con, guild_id))
        choices = []
        for e in db.get_active_events(con, guild_id):
            if current.lower() not in e["name"].lower():
                continue
            # Include the date so instances of a recurring event can be told apart.
            local = datetime.fromisoformat(e["event_datetime"]).replace(tzinfo=timezone.utc).astimezone(tz)
            when = f"{local:%a} {local.day} {local:%b %H:%M}"
            choices.append(app_commands.Choice(name=f"{e['name'][:80]} — {when}", value=e["id"]))
        return choices[:25]

    @app_commands.command(name="missing-rsvps", description="List roster members who haven't RSVPed to an event")
    @app_commands.describe(event_id="Event to check")
    @app_commands.guild_only()
    @app_commands.autocomplete(event_id=_event_autocomplete)
    async def missing_rsvps(self, interaction: discord.Interaction, event_id: int) -> None:
        sheet_url = os.getenv("ROSTER_SHEET_URL")
        if not sheet_url:
            await interaction.response.send_message(
                "No roster sheet is configured (`ROSTER_SHEET_URL` is not set).", ephemeral=True
            )
            return

        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["guild_id"] != str(interaction.guild_id):
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return

        await interaction.response.defer()
        try:
            roster, skipped = await fetch_roster(sheet_url)
        except RosterError as e:
            await interaction.followup.send(str(e))
            return

        responded = {r["user_id"] for r in db.get_rsvps_for_event(con, event_id)}
        missing = [m for m in roster if m["user_id"] not in responded]

        log.info(
            "Missing RSVPs for event %s requested by user=%s in guild=%s: %d of %d",
            event_id, interaction.user.id, interaction.guild_id, len(missing), len(roster),
        )
        await interaction.followup.send(
            embed=build_missing_rsvps_embed(event, missing, len(roster), skipped)
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Roster(bot))
