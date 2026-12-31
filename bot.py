import json
import logging
import os

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

import db
import views

load_dotenv()

log = logging.getLogger(__name__)


class RugbyBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        # Reading reel links needs a privileged intent, and login fails if it's requested without
        # being enabled in the Developer Portal, so only ask for it when the feature is on.
        self.reel_embed_host = os.getenv("REEL_EMBED_HOST", "").strip()
        intents.message_content = bool(self.reel_embed_host)
        super().__init__(command_prefix="!", intents=intents)
        self.db_path = os.getenv("DB_PATH", "data/rugby.db")
        self.con = None
        self.tree.on_error = self.on_app_command_error

    async def setup_hook(self) -> None:
        log.info("Initializing database at %s", self.db_path)
        db.init_db(self.db_path)
        self.con = db.get_connection(self.db_path)

        await self.load_extension("cogs.events")
        log.info("Loaded cogs.events extension")
        await self.load_extension("cogs.roster")
        log.info("Loaded cogs.roster extension")
        if self.reel_embed_host:
            await self.load_extension("cogs.reels")
            log.info("Loaded cogs.reels extension (embedding via %s)", self.reel_embed_host)

        active_events = db.get_active_events(self.con, guild_id=None)
        for event in active_events:
            options = json.loads(event["rsvp_options"])
            self.add_view(views.RSVPView(event["id"], options))
        log.info("Restored %d persistent RSVP view(s)", len(active_events))

        guild_id = os.getenv("GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            # Wipe any leftover global commands for this token so the guild-scoped
            # copies above don't show up twice in the command picker.
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            log.info("Synced %d command(s) to dev guild %s", len(synced), guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d command(s) globally", len(synced))

    async def on_ready(self) -> None:
        log.info("Logged in as %s (ID: %s)", self.user, self.user.id)

    async def on_message(self, message: discord.Message) -> None:
        # The bot only has slash commands. Without this override, turning on message content
        # would also activate discord.py's built-in "!" command handling (e.g. "!help").
        # Cog on_message listeners still run.
        pass

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        command_name = interaction.command.name if interaction.command else "unknown"
        log.error(
            "Unhandled error in /%s (guild=%s user=%s)",
            command_name,
            interaction.guild_id,
            interaction.user.id,
            exc_info=error,
        )
        message = "Something went wrong running that command. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass

    async def close(self) -> None:
        log.info("Shutting down")
        if self.con:
            self.con.close()
        await super().close()


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN is not set in environment / .env file")

    log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    discord.utils.setup_logging(level=log_level, root=True)

    bot = RugbyBot()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
