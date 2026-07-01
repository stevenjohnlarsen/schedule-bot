import json
import os

import discord
from discord.ext import commands
from dotenv import load_dotenv

import db
import views

load_dotenv()


class RugbyBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.guilds = True
        super().__init__(command_prefix="!", intents=intents)
        self.db_path = os.getenv("DB_PATH", "data/rugby.db")
        self.con = None

    async def setup_hook(self) -> None:
        db.init_db(self.db_path)
        self.con = db.get_connection(self.db_path)

        await self.load_extension("cogs.events")

        for event in db.get_active_events(self.con, guild_id=None):
            options = json.loads(event["rsvp_options"])
            self.add_view(views.RSVPView(event["id"], options))

        guild_id = os.getenv("GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            # Wipe any leftover global commands for this token so the guild-scoped
            # copies above don't show up twice in the command picker.
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
        else:
            await self.tree.sync()

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user} (ID: {self.user.id})")

    async def close(self) -> None:
        if self.con:
            self.con.close()
        await super().close()


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN is not set in environment / .env file")
    bot = RugbyBot()
    bot.run(token)


if __name__ == "__main__":
    main()
