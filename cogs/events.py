from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import dateparser
import discord
from discord import app_commands
from discord.ext import commands

import db
from utils import build_event_embed, build_upcoming_embed, refresh_upcoming_messages
from views import RSVPView

DATETIME_HINT = "e.g. Saturday 2pm  /  5 July 14:00  /  next Friday 3pm"

_DATEPARSER_SETTINGS = {
    "PREFER_DATES_FROM": "future",
    "RETURN_AS_TIMEZONE_AWARE": True,
    "TIMEZONE": "UTC",
    "TO_TIMEZONE": "UTC",
}


def parse_datetime(value: str) -> datetime | None:
    return dateparser.parse(value.strip(), settings=_DATEPARSER_SETTINGS)


class EventCreateModal(discord.ui.Modal, title="Create Event"):
    event_name = discord.ui.TextInput(label="Event Name", max_length=100)
    event_datetime = discord.ui.TextInput(
        label="When?",
        placeholder=DATETIME_HINT,
        max_length=50,
    )
    location = discord.ui.TextInput(label="Location", max_length=200, required=False)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )
    rsvp_options = discord.ui.TextInput(
        label="RSVP Options (comma-separated, min 2)",
        placeholder="Playing, Watching, Can't make it",
        max_length=300,
    )

    def __init__(self, channel: discord.TextChannel) -> None:
        super().__init__()
        self.target_channel = channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value)
        if dt is None:
            await interaction.response.send_message(
                f"Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
                ephemeral=True,
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await interaction.response.send_message(
                "The event date must be in the future.", ephemeral=True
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
            description=self.description.value.strip(),
            location=self.location.value.strip(),
            event_datetime=dt.isoformat(),
            rsvp_options=options,
            creator_id=str(interaction.user.id),
            channel_id=str(self.target_channel.id),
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
                description=self.description.value.strip() or discord.utils.MISSING,
                start_time=dt,
                end_time=dt + timedelta(hours=2),
                entity_type=discord.EntityType.external,
                location=self.location.value.strip() or "TBD",
                privacy_level=discord.PrivacyLevel.guild_only,
            )
            db.set_event_scheduled_id(con, event_id, str(scheduled.id))
        except discord.HTTPException as e:
            print(f"Failed to create Discord scheduled event: {e}")

        await refresh_upcoming_messages(interaction.client, str(interaction.guild_id))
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
    location = discord.ui.TextInput(label="Location", max_length=200, required=False)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, event: sqlite3.Row) -> None:
        super().__init__()
        self.event_row = event
        stored_dt = datetime.fromisoformat(event["event_datetime"])
        self.event_name.default = event["name"]
        self.event_datetime.default = stored_dt.strftime(DATETIME_FORMAT)
        self.location.default = event["location"] or ""
        self.description.default = event["description"] or ""

    async def on_submit(self, interaction: discord.Interaction) -> None:
        dt = parse_datetime(self.event_datetime.value)
        if dt is None:
            await interaction.response.send_message(
                f"Couldn't understand that date. Try something like `Saturday 2pm` or `5 July 14:00`.",
                ephemeral=True,
            )
            return

        if dt <= datetime.now(tz=timezone.utc):
            await interaction.response.send_message(
                "The event date must be in the future.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        con = interaction.client.con
        event_id = self.event_row["id"]

        db.update_event(
            con,
            event_id=event_id,
            name=self.event_name.value.strip(),
            description=self.description.value.strip(),
            location=self.location.value.strip(),
            event_datetime=dt.isoformat(),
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
                    description=self.description.value.strip() or None,
                    start_time=dt,
                    end_time=dt + timedelta(hours=2),
                    location=self.location.value.strip() or "TBD",
                )
            except discord.HTTPException:
                pass

        await refresh_upcoming_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send("Event updated!", ephemeral=True)


class Events(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="create-event", description="Create a new team event")
    @app_commands.describe(channel="Channel to post the RSVP message in")
    async def create_event(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ) -> None:
        await interaction.response.send_modal(EventCreateModal(channel))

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

        await refresh_upcoming_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(
            f"Event **{event['name']}** has been cancelled.", ephemeral=True
        )

    @app_commands.command(name="upcoming", description="Post or update the upcoming events list here")
    async def upcoming(self, interaction: discord.Interaction) -> None:
        con = interaction.client.con
        guild_id = str(interaction.guild_id)
        channel_id = str(interaction.channel_id)

        events = db.get_active_events(con, guild_id)
        embed = build_upcoming_embed(events, con)

        rows = db.get_upcoming_messages(con, guild_id)
        existing = next((r for r in rows if r["channel_id"] == channel_id), None)

        if existing:
            try:
                msg = await interaction.channel.fetch_message(int(existing["message_id"]))
                await msg.edit(embed=embed)
                await interaction.response.send_message(
                    "Upcoming events message updated!", ephemeral=True
                )
                return
            except discord.NotFound:
                db.delete_upcoming_message(con, guild_id, channel_id)

        msg = await interaction.channel.send(embed=embed)
        db.set_upcoming_message(con, guild_id, channel_id, str(msg.id))
        await interaction.response.send_message(
            "Upcoming events message posted!", ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Events(bot))
