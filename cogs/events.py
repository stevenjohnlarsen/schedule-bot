from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import dateparser
import discord
import pytimeparse
from dateutil.relativedelta import relativedelta
from discord import app_commands
from discord.ext import commands, tasks

import db
from utils import (
    build_event_embed,
    build_schedule_embed,
    can_manage_event,
    filter_events_by_channels,
    post_or_move_schedule_message,
    refresh_schedule_messages,
)
from views import RSVPView

log = logging.getLogger(__name__)

DATETIME_HINT = "e.g. Saturday 2pm  /  5 July 14:00  /  next Friday 3pm"
DURATION_HINT = "e.g. 90 minutes  /  2 hours  /  1h 30m"

_DATEPARSER_SETTINGS = {
    "PREFER_DATES_FROM": "future",
    "RETURN_AS_TIMEZONE_AWARE": True,
    "TO_TIMEZONE": "UTC",
    # Matches the day-first format the edit modal displays and re-submits (%d/%m/%Y),
    # otherwise ambiguous numeric dates like 12/07/2026 get parsed as MDY (Dec 7 instead of 12 July).
    "DATE_ORDER": "DMY",
}

_ALL_TIMEZONES = sorted(available_timezones())


def parse_datetime(value: str, tz_name: str = "UTC") -> datetime | None:
    settings = {**_DATEPARSER_SETTINGS, "TIMEZONE": tz_name}
    return dateparser.parse(value.strip(), settings=settings)


def _next_dt(dt: datetime, recurrence: str, tz_name: str = "UTC") -> datetime:
    # Step in the server's local wall-clock time, not UTC, so a 7 PM event stays at
    # 7 PM when daylight saving starts or ends between instances.
    local = dt.astimezone(ZoneInfo(tz_name))
    if recurrence == "weekly":
        local += timedelta(weeks=1)
    elif recurrence == "monthly":
        local += relativedelta(months=1)
    return local.astimezone(timezone.utc)


def parse_duration(value: str) -> int | None:
    seconds = pytimeparse.parse(value.strip())
    if seconds is None or seconds <= 0:
        return None
    return max(1, round(seconds / 60))


_MODAL_FIELD_NAMES = ("event_name", "event_datetime", "duration", "description", "image_url")


class _RetryView(discord.ui.View):
    # Discord only allows a modal to be opened in response to a component interaction,
    # not directly in response to a modal submission — so the retry has to go through a button.
    def __init__(self, retry_modal: discord.ui.Modal) -> None:
        super().__init__(timeout=300)
        self._retry_modal = retry_modal

    @discord.ui.button(label="Try Again", style=discord.ButtonStyle.primary)
    async def retry(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(self._retry_modal)
        self.stop()


async def _reopen_with_error(
    interaction: discord.Interaction,
    source: discord.ui.Modal,
    retry_modal: discord.ui.Modal,
    error_message: str,
) -> None:
    # Pre-fill the retry modal instead of dropping the user's input on error.
    for field in _MODAL_FIELD_NAMES:
        getattr(retry_modal, field).default = getattr(source, field).value
    await interaction.response.send_message(
        error_message, view=_RetryView(retry_modal), ephemeral=True
    )


async def _on_modal_error(
    interaction: discord.Interaction, modal_name: str, error: Exception
) -> None:
    log.error(
        "Unhandled error in %s (guild=%s user=%s)",
        modal_name,
        interaction.guild_id,
        interaction.user.id,
        exc_info=error,
    )
    message = "Something went wrong submitting that. Please try again."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


RSVP_PRESETS = [
    "Yes, No, Maybe",
    "Playing, Watching, Can't make it",
    "Going, Not Going",
    "Available, Unavailable, Maybe",
]


class EventCreateModal(discord.ui.Modal, title="Create Event"):
    event_name = discord.ui.TextInput(label="Event Name", max_length=100)
    event_datetime = discord.ui.TextInput(
        label="When?",
        placeholder=DATETIME_HINT,
        max_length=50,
    )
    duration = discord.ui.TextInput(
        label="Duration",
        placeholder=DURATION_HINT,
        max_length=30,
    )
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )
    image_url = discord.ui.TextInput(
        label="Image URL (optional)",
        placeholder="https://example.com/image.png",
        max_length=500,
        required=False,
    )

    def __init__(
        self,
        channel: discord.TextChannel,
        recurrence: str | None,
        instances: int = 1,
        rsvp_options: str = "Yes, No, Maybe",
        tz_name: str = "UTC",
    ) -> None:
        super().__init__()
        self.target_channel = channel
        self.recurrence = recurrence
        self.instances = instances
        self._rsvp_options = rsvp_options
        self.tz_name = tz_name
        self.event_datetime.placeholder = f"{DATETIME_HINT}  ({tz_name})"

    def _retry(self) -> "EventCreateModal":
        return EventCreateModal(
            self.target_channel, self.recurrence, self.instances, self._rsvp_options, self.tz_name
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _on_modal_error(interaction, "EventCreateModal", error)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value, self.tz_name)
        if dt is None:
            await _reopen_with_error(
                interaction, self, self._retry(),
                "Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await _reopen_with_error(
                interaction, self, self._retry(), "The event date must be in the future."
            )
            return

        duration_mins = parse_duration(self.duration.value)
        if duration_mins is None:
            await _reopen_with_error(
                interaction, self, self._retry(),
                "Couldn't understand that duration. Try something like `90 minutes` or `2 hours`.",
            )
            return

        options = [o.strip() for o in self._rsvp_options.split(",") if o.strip()]
        if len(options) < 2:
            await interaction.response.send_message(
                "Provide at least 2 RSVP options.", ephemeral=True
            )
            return

        perms = self.target_channel.permissions_for(interaction.guild.me)
        if not perms.view_channel or not perms.send_messages:
            await interaction.response.send_message(
                f"I don't have permission to post in {self.target_channel.mention}. "
                "Please grant me **View Channel** and **Send Messages** in that channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        con = interaction.client.con
        name = self.event_name.value.strip()
        description = self.description.value.strip()
        image_url = self.image_url.value.strip() or None

        # Create the first event to get an ID to use as the group ID
        first_id = db.create_event(
            con,
            guild_id=str(interaction.guild_id),
            name=name,
            description=description,
            location="",
            event_datetime=dt.isoformat(),
            rsvp_options=options,
            creator_id=str(interaction.user.id),
            channel_id=str(self.target_channel.id),
            duration_minutes=duration_mins,
            recurrence=self.recurrence,
            recurrence_group_id=None,
            recurrence_instances=self.instances,
            image_url=image_url,
        )
        group_id = str(first_id)
        db.set_recurrence_group_id(con, first_id, group_id)

        # Build and post all instance pool events
        instance_dt = dt
        for i in range(self.instances):
            event_id = first_id if i == 0 else db.create_event(
                con,
                guild_id=str(interaction.guild_id),
                name=name,
                description=description,
                location="",
                event_datetime=instance_dt.isoformat(),
                rsvp_options=options,
                creator_id=str(interaction.user.id),
                channel_id=str(self.target_channel.id),
                duration_minutes=duration_mins,
                recurrence=self.recurrence,
                recurrence_group_id=group_id,
                recurrence_instances=self.instances,
                image_url=image_url,
            )

            view = RSVPView(event_id, options)
            interaction.client.add_view(view)

            event = db.get_event(con, event_id)
            embed = build_event_embed(event, [])
            message = await self.target_channel.send(embed=embed, view=view)
            db.set_event_message_id(con, event_id, str(message.id))

            try:
                scheduled = await interaction.guild.create_scheduled_event(
                    name=name,
                    start_time=instance_dt,
                    end_time=instance_dt + timedelta(minutes=duration_mins),
                    entity_type=discord.EntityType.external,
                    location="TBD",
                    privacy_level=discord.PrivacyLevel.guild_only,
                )
                db.set_event_scheduled_id(con, event_id, str(scheduled.id))
            except discord.HTTPException as e:
                log.warning("Failed to create Discord scheduled event for event %s: %s", event_id, e)

            if self.recurrence and i < self.instances - 1:
                instance_dt = _next_dt(instance_dt, self.recurrence, self.tz_name)

        log.info(
            "Event %r (id=%s) created by user=%s in guild=%s channel=%s (instances=%d, recurrence=%s)",
            name, first_id, interaction.user.id, interaction.guild_id, self.target_channel.id,
            self.instances, self.recurrence,
        )
        await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(
            f"Event **{name}** created in {self.target_channel.mention}!"
            + (f" ({self.instances} instances)" if self.instances > 1 else ""),
            ephemeral=True,
        )


async def _apply_event_edit(
    interaction: discord.Interaction,
    con: sqlite3.Connection,
    event_row: sqlite3.Row,
    name: str,
    description: str,
    image_url: str | None,
    duration_mins: int,
    dt: datetime,
) -> None:
    event_id = event_row["id"]
    db.update_event(
        con,
        event_id=event_id,
        name=name,
        description=description,
        location="",
        event_datetime=dt.isoformat(),
        duration_minutes=duration_mins,
        image_url=image_url,
    )

    event = db.get_event(con, event_id)
    rsvps = db.get_rsvps_for_event(con, event_id)
    options = json.loads(event["rsvp_options"])
    embed = build_event_embed(event, rsvps)
    view = RSVPView(event_id, options)

    try:
        channel = interaction.client.get_channel(int(event["channel_id"]))
        if channel and event["message_id"]:
            msg = await channel.fetch_message(int(event["message_id"]))
            await msg.edit(embed=embed, view=view)
    except discord.NotFound:
        pass

    if event["guild_scheduled_event_id"]:
        try:
            scheduled = await interaction.guild.fetch_scheduled_event(
                int(event["guild_scheduled_event_id"])
            )
            await scheduled.edit(
                name=name,
                start_time=dt,
                end_time=dt + timedelta(minutes=duration_mins),
            )
        except discord.HTTPException:
            pass


class EventEditModal(discord.ui.Modal, title="Edit Event"):
    event_name = discord.ui.TextInput(label="Event Name", max_length=100)
    event_datetime = discord.ui.TextInput(
        label="When?",
        placeholder=DATETIME_HINT,
        max_length=50,
    )
    duration = discord.ui.TextInput(
        label="Duration",
        placeholder=DURATION_HINT,
        max_length=30,
    )
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )
    image_url = discord.ui.TextInput(
        label="Image URL (optional)",
        placeholder="https://example.com/image.png",
        max_length=500,
        required=False,
    )

    def __init__(self, event: sqlite3.Row, tz_name: str = "UTC", apply_to_future: bool = False) -> None:
        super().__init__(title="Edit Event (this + future)" if apply_to_future else "Edit Event")
        self.event_row = event
        self.tz_name = tz_name
        self.apply_to_future = apply_to_future
        stored_dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
        local_dt = stored_dt.astimezone(ZoneInfo(tz_name))
        self.event_name.default = event["name"]
        self.event_datetime.default = local_dt.strftime("%d/%m/%Y %H:%M")
        self.event_datetime.placeholder = f"{DATETIME_HINT}  ({tz_name})"
        self.duration.default = f"{event['duration_minutes']} minutes"
        self.description.default = event["description"] or ""
        self.image_url.default = event["image_url"] or ""

    def _retry(self) -> "EventEditModal":
        return EventEditModal(self.event_row, self.tz_name, self.apply_to_future)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _on_modal_error(interaction, "EventEditModal", error)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value, self.tz_name)
        if dt is None:
            await _reopen_with_error(
                interaction, self, self._retry(),
                "Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await _reopen_with_error(
                interaction, self, self._retry(), "The event date must be in the future."
            )
            return

        duration_mins = parse_duration(self.duration.value)
        if duration_mins is None:
            await _reopen_with_error(
                interaction, self, self._retry(),
                "Couldn't understand that duration. Try something like `90 minutes` or `2 hours`.",
            )
            return

        await interaction.response.defer(ephemeral=True)
        con = interaction.client.con
        event_id = self.event_row["id"]
        name = self.event_name.value.strip()
        description = self.description.value.strip()
        image_url = self.image_url.value.strip() or None

        series_events = []
        if self.apply_to_future and self.event_row["recurrence_group_id"]:
            original_dt = datetime.fromisoformat(self.event_row["event_datetime"]).replace(tzinfo=timezone.utc)
            delta = dt - original_dt
            group_events = db.get_active_events_in_group(con, self.event_row["recurrence_group_id"])
            series_events = [
                e for e in group_events
                if datetime.fromisoformat(e["event_datetime"]).replace(tzinfo=timezone.utc) >= original_dt
            ]

        if series_events:
            for ev in series_events:
                if ev["id"] == event_id:
                    ev_dt = dt
                else:
                    ev_dt = datetime.fromisoformat(ev["event_datetime"]).replace(tzinfo=timezone.utc) + delta
                await _apply_event_edit(interaction, con, ev, name, description, image_url, duration_mins, ev_dt)

            log.info(
                "Event series %s edited (%d instance(s)) by user=%s in guild=%s",
                self.event_row["recurrence_group_id"], len(series_events), interaction.user.id, interaction.guild_id,
            )
            await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
            await interaction.followup.send(
                f"Updated {len(series_events)} events in the series!", ephemeral=True
            )
        else:
            await _apply_event_edit(interaction, con, self.event_row, name, description, image_url, duration_mins, dt)
            log.info("Event %s edited by user=%s in guild=%s", event_id, interaction.user.id, interaction.guild_id)
            await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
            await interaction.followup.send("Event updated!", ephemeral=True)


class Events(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.expiry_check.start()

    async def cog_unload(self) -> None:
        self.expiry_check.cancel()

    @tasks.loop(minutes=5)
    async def expiry_check(self) -> None:
        expired = db.get_events_to_expire(self.bot.con)
        for event in expired:
            db.expire_event(self.bot.con, event["id"])
            log.info("Event %s (%r) expired in guild=%s", event["id"], event["name"], event["guild_id"])

            channel = self.bot.get_channel(int(event["channel_id"]))
            if channel and event["message_id"]:
                try:
                    msg = await channel.fetch_message(int(event["message_id"]))
                    await msg.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException as e:
                    log.warning("Failed to delete expired event message for event %s: %s", event["id"], e)

            if event["guild_scheduled_event_id"]:
                try:
                    guild = self.bot.get_guild(int(event["guild_id"]))
                    if guild:
                        scheduled = await guild.fetch_scheduled_event(
                            int(event["guild_scheduled_event_id"])
                        )
                        await scheduled.cancel()
                except (discord.HTTPException, ValueError):
                    pass

            if event["recurrence"]:
                await self._spawn_next_recurrence(event)

            await refresh_schedule_messages(self.bot, event["guild_id"])

    @expiry_check.before_loop
    async def before_expiry_check(self) -> None:
        await self.bot.wait_until_ready()

    async def _spawn_next_recurrence(self, event: sqlite3.Row) -> None:
        if not event["recurrence"] or not event["recurrence_group_id"]:
            return

        group_id = event["recurrence_group_id"]
        target = event["recurrence_instances"]
        active = db.count_active_in_group(self.bot.con, group_id)
        if active >= target:
            return

        channel = self.bot.get_channel(int(event["channel_id"]))
        if not channel:
            return

        options = json.loads(event["rsvp_options"])
        duration = event["duration_minutes"]
        guild = self.bot.get_guild(int(event["guild_id"]))
        tz_name = db.get_guild_timezone(self.bot.con, event["guild_id"])

        # Find the furthest future event in the group to base next_dt off
        latest = self.bot.con.execute(
            "SELECT event_datetime FROM events WHERE recurrence_group_id = ? AND status = 'active' ORDER BY event_datetime DESC LIMIT 1",
            (group_id,),
        ).fetchone()
        base_dt = datetime.fromisoformat(latest["event_datetime"]).replace(tzinfo=timezone.utc) if latest else \
                  datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)

        for _ in range(target - active):
            next_dt = _next_dt(base_dt, event["recurrence"], tz_name)
            new_id = db.create_event(
                self.bot.con,
                guild_id=event["guild_id"],
                name=event["name"],
                description=event["description"] or "",
                location=event["location"] or "",
                event_datetime=next_dt.isoformat(),
                rsvp_options=options,
                creator_id=event["creator_id"],
                channel_id=event["channel_id"],
                duration_minutes=duration,
                recurrence=event["recurrence"],
                recurrence_group_id=group_id,
                recurrence_instances=target,
            )

            view = RSVPView(new_id, options)
            self.bot.add_view(view)

            new_event = db.get_event(self.bot.con, new_id)
            embed = build_event_embed(new_event, [])
            msg = await channel.send(embed=embed, view=view)
            db.set_event_message_id(self.bot.con, new_id, str(msg.id))
            log.info(
                "Spawned next %s recurrence for group=%s: event %s at %s",
                event["recurrence"], group_id, new_id, next_dt.isoformat(),
            )

            if guild:
                try:
                    scheduled = await guild.create_scheduled_event(
                        name=event["name"],
                        start_time=next_dt,
                        end_time=next_dt + timedelta(minutes=duration),
                        entity_type=discord.EntityType.external,
                        location=event["location"] or "TBD",
                        privacy_level=discord.PrivacyLevel.guild_only,
                    )
                    db.set_event_scheduled_id(self.bot.con, new_id, str(scheduled.id))
                except discord.HTTPException as e:
                    log.warning("Failed to create recurring Discord scheduled event for event %s: %s", new_id, e)

            base_dt = next_dt

    async def _rsvp_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return [
            app_commands.Choice(name=preset, value=preset)
            for preset in RSVP_PRESETS
            if current.lower() in preset.lower()
        ]

    @app_commands.command(name="create-event", description="Create a new team event")
    @app_commands.describe(
        channel="Channel to post the RSVP message in",
        rsvp_options="RSVP options (comma-separated, min 2)",
        recurrence="Does this event repeat?",
        instances="How many upcoming instances to keep posted at once (default 1, max 10)",
    )
    @app_commands.choices(recurrence=[
        app_commands.Choice(name="One-off", value="none"),
        app_commands.Choice(name="Weekly", value="weekly"),
        app_commands.Choice(name="Monthly", value="monthly"),
    ])
    @app_commands.autocomplete(rsvp_options=_rsvp_autocomplete)
    async def create_event(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        rsvp_options: str = "Yes, No, Maybe",
        recurrence: app_commands.Choice[str] = None,
        instances: int = 1,
    ) -> None:
        rec = None if recurrence is None or recurrence.value == "none" else recurrence.value
        instances = max(1, min(instances, 10))
        if rec is None:
            instances = 1
        tz_name = db.get_guild_timezone(interaction.client.con, str(interaction.guild_id))
        await interaction.response.send_modal(
            EventCreateModal(channel, rec, instances, rsvp_options, tz_name)
        )

    async def _event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        con = interaction.client.con
        guild_id = str(interaction.guild_id)
        events = (
            db.get_active_events(con, guild_id)
            if interaction.user.guild_permissions.manage_guild
            else db.get_creator_active_events(con, guild_id=guild_id, creator_id=str(interaction.user.id))
        )
        return [
            app_commands.Choice(name=e["name"], value=e["id"])
            for e in events
            if current.lower() in e["name"].lower()
        ][:25]

    @app_commands.command(name="edit-event", description="Edit an event (yours, or any event if you can Manage Server)")
    @app_commands.describe(
        event_id="Event to edit",
        apply_to_future="Apply changes to this and all future events in the series (default: this event only)",
    )
    @app_commands.autocomplete(event_id=_event_autocomplete)
    async def edit_event(
        self, interaction: discord.Interaction, event_id: int, apply_to_future: bool = False
    ) -> None:
        event = db.get_event(interaction.client.con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if not can_manage_event(interaction, event):
            await interaction.response.send_message(
                "Only the event creator or someone with Manage Server can edit this event.", ephemeral=True
            )
            return
        tz_name = db.get_guild_timezone(interaction.client.con, str(interaction.guild_id))
        await interaction.response.send_modal(EventEditModal(event, tz_name, apply_to_future))

    @app_commands.command(name="cancel-event", description="Cancel an event (yours, or any event if you can Manage Server)")
    @app_commands.describe(
        event_id="Event to cancel",
        apply_to_future="Cancel this and all future events in the series (default: this event only)",
    )
    @app_commands.autocomplete(event_id=_event_autocomplete)
    async def cancel_event(
        self,
        interaction: discord.Interaction,
        event_id: int,
        apply_to_future: bool = False,
    ) -> None:
        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if not can_manage_event(interaction, event):
            await interaction.response.send_message(
                "Only the event creator or someone with Manage Server can cancel this event.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        if apply_to_future and event["recurrence_group_id"]:
            original_dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
            group_events = db.get_active_events_in_group(con, event["recurrence_group_id"])
            events_to_cancel = [
                e for e in group_events
                if datetime.fromisoformat(e["event_datetime"]).replace(tzinfo=timezone.utc) >= original_dt
            ]
        else:
            events_to_cancel = [event]

        for ev in events_to_cancel:
            db.cancel_event(con, ev["id"])

            channel = interaction.client.get_channel(int(ev["channel_id"]))
            if channel and ev["message_id"]:
                try:
                    msg = await channel.fetch_message(int(ev["message_id"]))
                    await msg.delete()
                except (discord.NotFound, discord.HTTPException):
                    pass

            if ev["guild_scheduled_event_id"]:
                try:
                    scheduled = await interaction.guild.fetch_scheduled_event(
                        int(ev["guild_scheduled_event_id"])
                    )
                    await scheduled.cancel()
                except (discord.HTTPException, ValueError):
                    pass

        # Spawn a replacement only when cancelling a single instance of a recurring series
        if not apply_to_future and event["recurrence"] and event["recurrence_group_id"]:
            await self._spawn_next_recurrence(event)

        label = "series" if apply_to_future and event["recurrence_group_id"] else "event"
        log.info(
            "Event %s %s %s (%d instance(s)) cancelled by user=%s in guild=%s",
            event["id"], label, [ev["id"] for ev in events_to_cancel], len(events_to_cancel),
            interaction.user.id, interaction.guild_id,
        )
        await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(
            f"**{event['name']}** {label} cancelled.", ephemeral=True
        )

    @app_commands.command(name="schedule", description="Post or update the upcoming events list here")
    @app_commands.describe(
        channel="Only show events posted in this channel (add more with channel_2 … channel_5)",
        channel_2="Also show events posted in this channel",
        channel_3="Also show events posted in this channel",
        channel_4="Also show events posted in this channel",
        channel_5="Also show events posted in this channel",
    )
    async def schedule(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
        channel_2: discord.TextChannel | None = None,
        channel_3: discord.TextChannel | None = None,
        channel_4: discord.TextChannel | None = None,
        channel_5: discord.TextChannel | None = None,
    ) -> None:
        # Slash commands have no list-of-channels option type, so take several optional ones.
        con = interaction.client.con
        guild_id = str(interaction.guild_id)
        channel_id = str(interaction.channel_id)
        picked = [c for c in (channel, channel_2, channel_3, channel_4, channel_5) if c]
        filter_channel_ids = list(dict.fromkeys(str(c.id) for c in picked))
        filter_value = ",".join(filter_channel_ids) or None

        events = filter_events_by_channels(db.get_active_events(con, guild_id), filter_channel_ids)
        embed = build_schedule_embed(events, con, filter_channel_ids, db.get_guild_timezone(con, guild_id))

        rows = db.get_upcoming_messages(con, guild_id)
        existing = next((r for r in rows if r["channel_id"] == channel_id), None)

        if existing:
            msg = await post_or_move_schedule_message(interaction.channel, int(existing["message_id"]), embed)
        else:
            msg = await interaction.channel.send(embed=embed)

        db.set_upcoming_message(con, guild_id, channel_id, str(msg.id), filter_value)
        log.info("Schedule list posted in guild=%s channel=%s by user=%s", guild_id, channel_id, interaction.user.id)
        await interaction.response.send_message(
            "Schedule posted!", ephemeral=True
        )

    async def _timezone_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        current_lower = current.lower()
        matches = [tz for tz in _ALL_TIMEZONES if current_lower in tz.lower()]
        return [app_commands.Choice(name=tz, value=tz) for tz in matches[:25]]

    @app_commands.command(
        name="set-timezone",
        description="Set the timezone used to interpret event times typed in this server",
    )
    @app_commands.describe(timezone="IANA timezone name, e.g. Pacific/Auckland, Australia/Sydney, Europe/London")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.autocomplete(timezone=_timezone_autocomplete)
    async def set_timezone(self, interaction: discord.Interaction, timezone: str) -> None:
        try:
            ZoneInfo(timezone)
        except ZoneInfoNotFoundError:
            await interaction.response.send_message(
                f"Unknown timezone `{timezone}`. Pick one of the autocompleted IANA names, "
                "e.g. `Pacific/Auckland`.",
                ephemeral=True,
            )
            return

        db.set_guild_timezone(interaction.client.con, str(interaction.guild_id), timezone)
        log.info("Guild %s timezone set to %s by user=%s", interaction.guild_id, timezone, interaction.user.id)
        await interaction.response.send_message(
            f"Timezone set to **{timezone}**. Event times you type from now on will be "
            "interpreted in this zone.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Events(bot))
