from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import discord

import db

if TYPE_CHECKING:
    import sqlite3


def build_event_embed(event: sqlite3.Row, rsvps: list[sqlite3.Row]) -> discord.Embed:
    options = json.loads(event["rsvp_options"])
    dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
    dt_end = dt + timedelta(minutes=event["duration_minutes"])

    colour = discord.Color.red() if event["status"] == "cancelled" else discord.Color.green()
    embed = discord.Embed(title=event["name"], colour=colour)

    if event["description"]:
        embed.description = event["description"]

    if event["image_url"]:
        embed.set_image(url=event["image_url"])

    time_value = f"{discord.utils.format_dt(dt, style='F')} → {discord.utils.format_dt(dt_end, style='t')}"
    embed.add_field(name="When", value=time_value, inline=False)

    if event["recurrence"]:
        embed.add_field(name="Repeats", value=event["recurrence"].capitalize(), inline=False)

    if event["status"] == "cancelled":
        embed.add_field(name="Status", value="CANCELLED", inline=False)

    # Blank separator before RSVP section
    embed.add_field(name="​", value="​", inline=False)

    rsvp_by_option: dict[str, list[str]] = {opt: [] for opt in options}
    for rsvp in rsvps:
        if rsvp["option"] in rsvp_by_option:
            rsvp_by_option[rsvp["option"]].append(rsvp["username"])

    for opt, names in rsvp_by_option.items():
        count = len(names)
        value = "\n".join(names) if names else "_No one yet_"
        embed.add_field(name=f"{opt} ({count})", value=value, inline=True)

    return embed


def build_schedule_embed(events: list[sqlite3.Row], con: sqlite3.Connection) -> discord.Embed:
    embed = discord.Embed(
        title="Upcoming Events",
        colour=discord.Color.blurple(),
    )

    if not events:
        embed.description = "_No upcoming events._"
        return embed

    for event in events:
        dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
        discord_ts = discord.utils.format_dt(dt, style="f")
        rsvps = db.get_rsvps_for_event(con, event["id"])
        options = json.loads(event["rsvp_options"])
        counts = {opt: 0 for opt in options}
        for rsvp in rsvps:
            if rsvp["option"] in counts:
                counts[rsvp["option"]] += 1

        counts_str = "  |  ".join(f"{opt}: {n}" for opt, n in counts.items())
        recurrence = f" ↻ {event['recurrence'].capitalize()}" if event["recurrence"] else ""
        if event["guild_scheduled_event_id"]:
            event_url = f"https://discord.com/events/{event['guild_id']}/{event['guild_scheduled_event_id']}"
            header = f"**[{event['name']}]({event_url})**{recurrence}"
        else:
            header = f"**{event['name']}**{recurrence}"
        embed.add_field(
            name="​",
            value=f"{header}\n{discord_ts}\n{counts_str}",
            inline=False,
        )

    return embed


async def refresh_schedule_messages(bot: discord.Client, guild_id: str) -> None:
    rows = db.get_upcoming_messages(bot.con, guild_id)
    if not rows:
        return

    events = db.get_active_events(bot.con, guild_id)
    embed = build_schedule_embed(events, bot.con)

    for row in rows:
        channel = bot.get_channel(int(row["channel_id"]))
        if channel is None:
            continue
        try:
            old_message = await channel.fetch_message(int(row["message_id"]))
            await old_message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            continue
        try:
            new_message = await channel.send(embed=embed)
            db.set_upcoming_message(bot.con, guild_id, str(row["channel_id"]), str(new_message.id))
        except discord.HTTPException:
            pass
