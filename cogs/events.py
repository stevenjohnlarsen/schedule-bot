from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import dateparser
import discord
import pytimeparse
from dateutil.relativedelta import relativedelta
from discord import app_commands
from discord.ext import commands, tasks

import db
from utils import build_event_embed, build_schedule_embed, refresh_schedule_messages
from views import RSVPView

DATETIME_HINT = "e.g. Saturday 2pm  /  5 July 14:00  /  next Friday 3pm"
DURATION_HINT = "e.g. 90 minutes  /  2 hours  /  1h 30m"

_DATEPARSER_SETTINGS = {
    "PREFER_DATES_FROM": "future",
    "RETURN_AS_TIMEZONE_AWARE": True,
    "TIMEZONE": "UTC",
    "TO_TIMEZONE": "UTC",
}


def parse_datetime(value: str) -> datetime | None:
    return dateparser.parse(value.strip(), settings=_DATEPARSER_SETTINGS)


def parse_duration(value: str) -> int | None:
    seconds = pytimeparse.parse(value.strip())
    if seconds is None or seconds <= 0:
        return None
    return max(1, round(seconds / 60))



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
    location = discord.ui.TextInput(label="Location", max_length=200, required=False)
    rsvp_options = discord.ui.TextInput(
        label="RSVP Options (comma-separated, min 2)",
        placeholder="Playing, Watching, Can't make it",
        max_length=300,
    )

    def __init__(self, channel: discord.TextChannel, recurrence: str | None) -> None:
        super().__init__()
        self.target_channel = channel
        self.recurrence = recurrence

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value)
        if dt is None:
            await interaction.response.send_message(
                "Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
                ephemeral=True,
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await interaction.response.send_message(
                "The event date must be in the future.", ephemeral=True
            )
            return

        duration_mins = parse_duration(self.duration.value)
        if duration_mins is None:
            await interaction.response.send_message(
                "Couldn't understand that duration. Try something like `90 minutes` or `2 hours`.",
                ephemeral=True,
            )
            return

        options = [o.strip() for o in self.rsvp_options.value.split(",") if o.strip()]
        if len(options) < 2:
            await interaction.response.send_message(
                "Provide at least 2 RSVP options.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        con = interaction.client.con
        event_id = db.create_event(
            con,
            guild_id=str(interaction.guild_id),
            name=self.event_name.value.strip(),
            description="",
            location=self.location.value.strip(),
            event_datetime=dt.isoformat(),
            rsvp_options=options,
            creator_id=str(interaction.user.id),
            channel_id=str(self.target_channel.id),
            duration_minutes=duration_mins,
            recurrence=self.recurrence,
        )

        view = RSVPView(event_id, options)
        interaction.client.add_view(view)

        event = db.get_event(con, event_id)
        embed = build_event_embed(event, [])
        message = await self.target_channel.send(embed=embed, view=view)
        db.set_event_message_id(con, event_id, str(message.id))

        try:
            scheduled = await interaction.guild.create_scheduled_event(
                name=self.event_name.value.strip(),
                start_time=dt,
                end_time=dt + timedelta(minutes=duration_mins),
                entity_type=discord.EntityType.external,
                location=self.location.value.strip() or "TBD",
                privacy_level=discord.PrivacyLevel.guild_only,
            )
            db.set_event_scheduled_id(con, event_id, str(scheduled.id))
        except discord.HTTPException as e:
            print(f"Failed to create Discord scheduled event: {e}")

        await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(
            f"Event **{self.event_name.value.strip()}** created in {self.target_channel.mention}!",
            ephemeral=True,
        )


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
    location = discord.ui.TextInput(label="Location", max_length=200, required=False)

    def __init__(self, event: sqlite3.Row) -> None:
        super().__init__()
        self.event_row = event
        stored_dt = datetime.fromisoformat(event["event_datetime"])
        self.event_name.default = event["name"]
        self.event_datetime.default = stored_dt.strftime("%d/%m/%Y %H:%M")
        self.duration.default = f"{event['duration_minutes']} minutes"
        self.location.default = event["location"] or ""

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value)
        if dt is None:
            await interaction.response.send_message(
                "Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
                ephemeral=True,
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await interaction.response.send_message(
                "The event date must be in the future.", ephemeral=True
            )
            return

        duration_mins = parse_duration(self.duration.value)
        if duration_mins is None:
            await interaction.response.send_message(
                "Couldn't understand that duration. Try something like `90 minutes` or `2 hours`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        con = interaction.client.con
        event_id = self.event_row["id"]

        db.update_event(
            con,
            event_id=event_id,
            name=self.event_name.value.strip(),
            description=self.event_row["description"] or "",
            location=self.location.value.strip(),
            event_datetime=dt.isoformat(),
            duration_minutes=duration_mins,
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
                    name=self.event_name.value.strip(),
                    start_time=dt,
                    end_time=dt + timedelta(minutes=duration_mins),
                    location=self.location.value.strip() or "TBD",
                )
            except discord.HTTPException:
                pass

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

            channel = self.bot.get_channel(int(event["channel_id"]))
            if channel and event["message_id"]:
                try:
                    msg = await channel.fetch_message(int(event["message_id"]))
                    await msg.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException as e:
                    print(f"Failed to delete expired event message: {e}")

            if event["guild_scheduled_event_id"]:
                try:
                    guild = self.bot.get_guild(int(event["guild_id"]))
                    if guild:
                        scheduled = await guild.fetch_scheduled_event(
                            int(event["guild_scheduled_event_id"])
                        )
                        await scheduled.cancel()
                except discord.HTTPException:
                    pass

            if event["recurrence"]:
                await self._spawn_next_recurrence(event)

            await refresh_schedule_messages(self.bot, event["guild_id"])

    @expiry_check.before_loop
    async def before_expiry_check(self) -> None:
        await self.bot.wait_until_ready()

    async def _spawn_next_recurrence(self, event: sqlite3.Row) -> None:
        dt = datetime.fromisoformat(event["event_datetime"]).replace(tzinfo=timezone.utc)
        if event["recurrence"] == "weekly":
            next_dt = dt + timedelta(weeks=1)
        elif event["recurrence"] == "monthly":
            next_dt = dt + relativedelta(months=1)
        else:
            return

        channel = self.bot.get_channel(int(event["channel_id"]))
        if not channel:
            return

        options = json.loads(event["rsvp_options"])
        duration = event["duration_minutes"]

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
        )

        view = RSVPView(new_id, options)
        self.bot.add_view(view)

        new_event = db.get_event(self.bot.con, new_id)
        embed = build_event_embed(new_event, [])
        msg = await channel.send(embed=embed, view=view)
        db.set_event_message_id(self.bot.con, new_id, str(msg.id))

        guild = self.bot.get_guild(int(event["guild_id"]))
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
                print(f"Failed to create recurring Discord scheduled event: {e}")

    @app_commands.command(name="create-event", description="Create a new team event")
    @app_commands.describe(
        channel="Channel to post the RSVP message in",
        recurrence="Does this event repeat?",
    )
    @app_commands.choices(recurrence=[
        app_commands.Choice(name="One-off", value="none"),
        app_commands.Choice(name="Weekly", value="weekly"),
        app_commands.Choice(name="Monthly", value="monthly"),
    ])
    async def create_event(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        recurrence: app_commands.Choice[str] = None,
    ) -> None:
        rec = None if recurrence is None or recurrence.value == "none" else recurrence.value
        await interaction.response.send_modal(EventCreateModal(channel, rec))

    async def _event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        events = db.get_creator_active_events(
            interaction.client.con,
            guild_id=str(interaction.guild_id),
            creator_id=str(interaction.user.id),
        )
        return [
            app_commands.Choice(name=e["name"], value=e["id"])
            for e in events
            if current.lower() in e["name"].lower()
        ][:25]

    @app_commands.command(name="edit-event", description="Edit one of your events")
    @app_commands.describe(event_id="Event to edit")
    @app_commands.autocomplete(event_id=_event_autocomplete)
    async def edit_event(self, interaction: discord.Interaction, event_id: int) -> None:
        event = db.get_event(interaction.client.con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if event["creator_id"] != str(interaction.user.id):
            await interaction.response.send_message(
                "Only the event creator can edit this event.", ephemeral=True
            )
            return
        await interaction.response.send_modal(EventEditModal(event))

    @app_commands.command(name="cancel-event", description="Cancel one of your events")
    @app_commands.describe(event_id="Event to cancel")
    @app_commands.autocomplete(event_id=_event_autocomplete)
    async def cancel_event(self, interaction: discord.Interaction, event_id: int) -> None:
        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        if event["creator_id"] != str(interaction.user.id):
            await interaction.response.send_message(
                "Only the event creator can cancel this event.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        db.cancel_event(con, event_id)
        event = db.get_event(con, event_id)
        rsvps = db.get_rsvps_for_event(con, event_id)
        options = json.loads(event["rsvp_options"])
        embed = build_event_embed(event, rsvps)
        view = RSVPView(event_id, options, disabled=True)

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
                await scheduled.cancel()
            except discord.HTTPException:
                pass

        await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(
            f"Event **{event['name']}** has been cancelled.", ephemeral=True
        )

    @app_commands.command(name="schedule", description="Post or update the upcoming events list here")
    async def schedule(self, interaction: discord.Interaction) -> None:
        con = interaction.client.con
        guild_id = str(interaction.guild_id)
        channel_id = str(interaction.channel_id)

        events = db.get_active_events(con, guild_id)
        embed = build_schedule_embed(events, con)

        rows = db.get_upcoming_messages(con, guild_id)
        existing = next((r for r in rows if r["channel_id"] == channel_id), None)

        if existing:
            try:
                msg = await interaction.channel.fetch_message(int(existing["message_id"]))
                await msg.edit(embed=embed)
                await interaction.response.send_message(
                    "Schedule updated!", ephemeral=True
                )
                return
            except discord.NotFound:
                db.delete_upcoming_message(con, guild_id, channel_id)

        msg = await interaction.channel.send(embed=embed)
        db.set_upcoming_message(con, guild_id, channel_id, str(msg.id))
        await interaction.response.send_message(
            "Schedule posted!", ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Events(bot))
