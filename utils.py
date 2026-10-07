from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import discord

import db

if TYPE_CHECKING:
    import sqlite3

log = logging.getLogger(__name__)


def can_manage_event(interaction: discord.Interaction, event: sqlite3.Row) -> bool:
    if str(interaction.user.id) == event["creator_id"]:
        return True
    return interaction.user.guild_permissions.manage_guild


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


def _rsvp_counts_str(event: sqlite3.Row, con: sqlite3.Connection) -> str:
    rsvps = db.get_rsvps_for_event(con, event["id"])
    options = json.loads(event["rsvp_options"])
    counts = {opt: 0 for opt in options}
    for rsvp in rsvps:
        if rsvp["option"] in counts:
            counts[rsvp["option"]] += 1
    return "  |  ".join(f"{opt}: {n}" for opt, n in counts.items())


def _event_line(event: sqlite3.Row, dt: datetime, con: sqlite3.Connection, show_date: bool) -> str:
    time_str = discord.utils.format_dt(dt, style="t")
    relative_str = discord.utils.format_dt(dt, style="R")
    recurrence = f" ↻ {event['recurrence'].capitalize()}" if event["recurrence"] else ""

    if event["message_id"]:
        event_url = f"https://discord.com/channels/{event['guild_id']}/{event['channel_id']}/{event['message_id']}"
        name = f"[**{event['name']}**]({event_url})"
    else:
        name = f"**{event['name']}**"

    date_prefix = f"{dt.strftime('%b')} {dt.day} " if show_date else ""
    counts_str = _rsvp_counts_str(event, con)
    return f"> {date_prefix}{time_str} {name}{recurrence}  {relative_str}\n> {counts_str}"


def _day_header(dt: datetime, today: date) -> str:
    delta_days = (dt.date() - today).days
    if delta_days == 0:
        label = "Today"
    elif delta_days == 1:
        label = "Tomorrow"
    else:
        label = dt.strftime("%A")
    return f"{label} [{dt.strftime('%b')} {dt.day}]"


# Discord caps a single embed field (like description) at 4096 chars; leave
# headroom for the truncation notice appended after the loop.
MAX_SCHEDULE_DESCRIPTION = 4000


def parse_channel_filter(value: str | None) -> list[str]:
    # upcoming_messages.filter_channel_id holds a comma-separated list of channel IDs
    # (a single ID from before multi-channel filters is just a list of one).
    return [c for c in value.split(",") if c] if value else []


def filter_events_by_channels(events: list[sqlite3.Row], channel_ids: list[str]) -> list[sqlite3.Row]:
    return [e for e in events if e["channel_id"] in channel_ids] if channel_ids else events


def build_schedule_embed(
    events: list[sqlite3.Row],
    con: sqlite3.Connection,
    filter_channel_ids: list[str] | None = None,
    tz_name: str = "UTC",
) -> discord.Embed:
    embed = discord.Embed(
        title="📋 Event Listings",
        colour=discord.Color.blurple(),
    )

    filter_note = (
        "_Showing events posted in " + ", ".join(f"<#{c}>" for c in filter_channel_ids) + "_"
        if filter_channel_ids
        else None
    )

    if not events:
        embed.description = filter_note + "\n\n_No upcoming events._" if filter_note else "_No upcoming events._"
        return embed

    # Day/month headings are plain text, so they can't adapt to each viewer like the
    # <t:...> timestamps do — compute them in the server's timezone instead of UTC,
    # otherwise evening events land under the next day.
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    week_cutoff = now + timedelta(days=7)

    lines: list[str] = ["_Times shown in your local timezone_"]
    if filter_note:
        lines.append(filter_note)
    lines.append("")
    current_group: str | None = None
    shown = 0

    for event in events:
        dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc).astimezone(tz)
        near = dt < week_cutoff
        group_label = _day_header(dt, now.date()) if near else dt.strftime("%B")

        new_lines = list(lines)
        if group_label != current_group:
            if current_group is not None:
                new_lines.append("")
            new_lines.append(f"**{group_label}**")
        new_lines.append(_event_line(event, dt, con, show_date=not near))

        if len("\n".join(new_lines)) > MAX_SCHEDULE_DESCRIPTION:
            break

        lines = new_lines
        current_group = group_label
        shown += 1

    remaining = len(events) - shown
    if remaining > 0:
        lines.append("")
        lines.append(f"_...and {remaining} more event{'s' if remaining != 1 else ''}_")

    embed.description = "\n".join(lines)
    return embed


def build_missing_rsvps_embed(
    event: sqlite3.Row, missing: list[dict], roster_size: int, skipped: int = 0
) -> discord.Embed:
    dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
    embed = discord.Embed(title=f"Not yet RSVPed: {event['name']}", colour=discord.Color.orange())
    if skipped:
        embed.set_footer(
            text=f"{skipped} roster row{'s' if skipped != 1 else ''} skipped (missing or invalid Discord ID)"
        )

    when = discord.utils.format_dt(dt, style="F")
    if not missing:
        embed.description = f"{when}\n\nEveryone on the roster has responded. 🎉"
        return embed

    # Label each leader's group with the position group(s) of their missing players,
    # most common first — normally a leader covers exactly one.
    positions: dict[str, Counter] = {}
    for m in missing:
        if m["position"]:
            positions.setdefault(m["leader"], Counter())[m["position"]] += 1

    def leader_heading(leader: str) -> str:
        groups = [p for p, _ in positions[leader].most_common()] if leader in positions else []
        return f"**{leader}** ({', '.join(groups)})" if groups else f"**{leader}**"

    ordered = sorted(
        missing, key=lambda m: (m["leader"] == "Unassigned", m["leader"].lower(), m["name"].lower())
    )

    lines = [when, f"**{len(missing)}** of {roster_size} roster members haven't responded."]
    current_leader: str | None = None
    shown = 0

    for member in ordered:
        new_lines = list(lines)
        if member["leader"] != current_leader:
            new_lines += ["", leader_heading(member["leader"])]
        # Mentions inside an embed render as clickable names but don't ping anyone.
        new_lines.append(f"• {member['name']} (<@{member['user_id']}>)")

        if len("\n".join(new_lines)) > MAX_SCHEDULE_DESCRIPTION:
            break

        lines = new_lines
        current_leader = member["leader"]
        shown += 1

    remaining = len(missing) - shown
    if remaining > 0:
        lines += ["", f"_...and {remaining} more_"]

    embed.description = "\n".join(lines)
    return embed


async def post_or_move_schedule_message(
    channel: discord.abc.Messageable, message_id: int, embed: discord.Embed
) -> discord.Message:
    # Edit in place if still the last message in the channel, otherwise delete and
    # repost so the schedule list stays pinned to the bottom.
    recent = [m async for m in channel.history(limit=1)]
    if recent and recent[0].id == message_id:
        await recent[0].edit(embed=embed)
        return recent[0]

    try:
        old_message = await channel.fetch_message(message_id)
        await old_message.delete()
    except discord.NotFound:
        pass

    return await channel.send(embed=embed)


async def refresh_schedule_messages(bot: discord.Client, guild_id: str) -> None:
    rows = db.get_upcoming_messages(bot.con, guild_id)
    if not rows:
        return

    all_events = db.get_active_events(bot.con, guild_id)
    tz_name = db.get_guild_timezone(bot.con, guild_id)

    for row in rows:
        channel = bot.get_channel(int(row["channel_id"]))
        if channel is None:
            log.warning("Schedule channel %s in guild=%s not found, skipping refresh", row["channel_id"], guild_id)
            continue

        filter_channel_ids = parse_channel_filter(row["filter_channel_id"])
        events = filter_events_by_channels(all_events, filter_channel_ids)
        embed = build_schedule_embed(events, bot.con, filter_channel_ids, tz_name)

        try:
            message = await post_or_move_schedule_message(channel, int(row["message_id"]), embed)
        except discord.HTTPException as e:
            log.warning(
                "Failed to refresh schedule message %s in guild=%s channel=%s: %s",
                row["message_id"], guild_id, row["channel_id"], e,
            )
            continue
        db.set_upcoming_message(bot.con, guild_id, str(row["channel_id"]), str(message.id), row["filter_channel_id"])
