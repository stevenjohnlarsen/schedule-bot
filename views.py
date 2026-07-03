from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import discord

import db
from utils import build_event_embed, refresh_schedule_messages

if TYPE_CHECKING:
    pass


class RSVPButton(discord.ui.Button):
    def __init__(self, label: str, event_id: int, disabled: bool = False) -> None:
        super().__init__(
            label=label,
            custom_id=f"rsvp:{event_id}:{label}",
            style=discord.ButtonStyle.primary,
            disabled=disabled,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        _, event_id_str, option = self.custom_id.split(":", 2)
        event_id = int(event_id_str)

        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["status"] == "cancelled":
            await interaction.response.send_message("This event is no longer active.", ephemeral=True)
            return

        db.upsert_rsvp(
            con,
            event_id=event_id,
            user_id=str(interaction.user.id),
            username=interaction.user.display_name,
            option=option,
        )

        rsvps = db.get_rsvps_for_event(con, event_id)
        embed = build_event_embed(event, rsvps)
        view = RSVPView(event_id, [btn.label for btn in self.view.children if isinstance(btn, RSVPButton)])

        await interaction.response.send_message(f"You RSVPed as **{option}**!", ephemeral=True)
        await interaction.message.edit(embed=embed, view=view)

        asyncio.create_task(
            refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        )


class EditButton(discord.ui.Button):
    def __init__(self, event_id: int, disabled: bool = False) -> None:
        super().__init__(
            label="Edit",
            custom_id=f"edit:{event_id}",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        from cogs.events import EventEditModal

        _, event_id_str = self.custom_id.split(":", 1)
        event_id = int(event_id_str)

        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("This event is no longer active.", ephemeral=True)
            return
        if str(interaction.user.id) != event["creator_id"]:
            await interaction.response.send_message("Only the event creator can edit this.", ephemeral=True)
            return

        tz_name = db.get_guild_timezone(con, str(interaction.guild_id))
        await interaction.response.send_modal(EventEditModal(event, tz_name))


class DeleteButton(discord.ui.Button):
    def __init__(self, event_id: int, disabled: bool = False) -> None:
        super().__init__(
            label="Delete",
            custom_id=f"delete:{event_id}",
            style=discord.ButtonStyle.danger,
            disabled=disabled,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        _, event_id_str = self.custom_id.split(":", 1)
        event_id = int(event_id_str)

        con = interaction.client.con
        event = db.get_event(con, event_id)
        if event is None or event["status"] != "active":
            await interaction.response.send_message("This event is no longer active.", ephemeral=True)
            return
        if str(interaction.user.id) != event["creator_id"]:
            await interaction.response.send_message("Only the event creator can delete this.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        db.cancel_event(con, event_id)

        if event["guild_scheduled_event_id"]:
            try:
                scheduled = await interaction.guild.fetch_scheduled_event(
                    int(event["guild_scheduled_event_id"])
                )
                await scheduled.cancel()
            except (discord.HTTPException, ValueError):
                pass

        try:
            await interaction.message.delete()
        except discord.HTTPException:
            pass

        await refresh_schedule_messages(interaction.client, str(interaction.guild_id))
        await interaction.followup.send(f"**{event['name']}** cancelled.", ephemeral=True)


class RSVPView(discord.ui.View):
    def __init__(self, event_id: int, options: list[str], disabled: bool = False) -> None:
        super().__init__(timeout=None)
        for option in options:
            self.add_item(RSVPButton(label=option, event_id=event_id, disabled=disabled))
        self.add_item(EditButton(event_id=event_id, disabled=disabled))
        self.add_item(DeleteButton(event_id=event_id, disabled=disabled))
