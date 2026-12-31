from __future__ import annotations

import logging
import re

import discord
from discord.ext import commands

log = logging.getLogger(__name__)

# Only reel links (/reel/ and /share/r/) are matched; every other Facebook link is left alone.
# Just the path is captured, so tracking parameters (?mibextid=... etc.) get dropped.
_REEL_RE = re.compile(
    r"https?://(?:(?:www|m|web)\.)?facebook\.com/(reel/\d+|share/r/[\w-]+)", re.IGNORECASE
)
# Links someone deliberately kept from embedding: `code`, ```code blocks``` and <links>.
_NO_EMBED_RE = re.compile(r"```.*?```|`[^`\n]*`|<https?://[^>\s]+>", re.DOTALL)
_SPOILER_RE = re.compile(r"\|\|.+?\|\|", re.DOTALL)

# Discord previews at most five links per message.
MAX_LINKS = 5


def build_reel_links(content: str, embed_host: str) -> list[str]:
    """Returns embeddable versions of the Facebook reel links in a message, spoilers kept."""
    content = _NO_EMBED_RE.sub(" ", content)
    spoilers = [m.span() for m in _SPOILER_RE.finditer(content)]

    links: dict[str, str] = {}
    for match in _REEL_RE.finditer(content):
        url = f"https://{embed_host}/{match.group(1)}"
        hidden = any(start < match.start() < end for start, end in spoilers)
        # The spaces stop Discord from reading the closing || as part of the link.
        links.setdefault(url, f"|| {url} ||" if hidden else url)
    return list(links.values())[:MAX_LINKS]


class Reels(commands.Cog):
    def __init__(self, bot: commands.Bot, embed_host: str) -> None:
        self.bot = bot
        self.embed_host = embed_host

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return

        links = build_reel_links(message.content, self.embed_host)
        if not links:
            return

        try:
            await message.reply("\n".join(links), mention_author=False)
        except discord.HTTPException as e:
            log.warning(
                "Failed to post reel embed in guild=%s channel=%s: %s", message.guild.id, message.channel.id, e
            )
            return

        # Hide Facebook's own preview so there aren't two. Needs Manage Messages; without it both show.
        if message.channel.permissions_for(message.guild.me).manage_messages:
            try:
                await message.edit(suppress=True)
            except discord.HTTPException as e:
                log.warning("Failed to hide original preview on message %s: %s", message.id, e)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Reels(bot, bot.reel_embed_host))
