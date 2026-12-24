import os
import logging

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ["DISCORD_TOKEN"]
MOD_ROLE_ID = int(os.environ["MOD_ROLE_ID"])


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

log = logging.getLogger(__name__)


class RockCaveBot(commands.Bot):
    async def setup_hook(self):
        # Load cogs
        await self.load_extension("cogs.reminder")
        await self.load_extension("cogs.seticon")
        await self.load_extension("cogs.exchange")
        await self.load_extension("cogs.embed")

        # Synchronize slash commands.
        await self.tree.sync()

        log.info("Slash commands synchronized.")


intents = discord.Intents.default()

bot = RockCaveBot(
    command_prefix="!",
    intents=intents,
)

bot.run(BOT_TOKEN)
