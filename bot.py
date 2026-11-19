import os
import sqlite3
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.environ["DISCORD_TOKEN"]
ROLE_ID = os.environ["ROLE_ID"]
CHANNEL_ID = int(os.environ["REMINDER_CHANNEL_ID"])
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata"))
DB_PATH = "reminders.db"


REMINDER_DAY = int(os.getenv("REMINDER_DAY", "3"))
REMINDER_HOUR = int(os.getenv("REMINDER_HOUR", "10"))
REMINDER_MINUTE = int(os.getenv("REMINDER_MINUTE", "0"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

log = logging.getLogger(__name__)


# --------------------------------------------------
# Persistent reminder state
# --------------------------------------------------


def init_db():
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS reminder_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_notified_week TEXT
            )
        """)

        db.execute("""
            INSERT OR IGNORE INTO reminder_state (id, last_notified_week)
            VALUES (1, NULL)
        """)


def get_last_notified_week():
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute(
            "SELECT last_notified_week FROM reminder_state WHERE id = 1"
        ).fetchone()

        return row[0] if row else None


def mark_notified(week: str):
    with sqlite3.connect(DB_PATH) as db:
        db.execute(
            """
            UPDATE reminder_state
            SET last_notified_week = ?
            WHERE id = 1
        """,
            (week,),
        )


# --------------------------------------------------
# Discord bot
# --------------------------------------------------

intents = discord.Intents.default()

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
)


synced = False


@bot.event
async def on_ready():
    global synced

    log.info("Logged in as %s", bot.user)

    if not synced:
        await bot.tree.sync()
        synced = True
        log.info("Slash commands synchronized.")

    if not reminder_loop.is_running():
        reminder_loop.start()


# --------------------------------------------------
# Weekly reminder
# --------------------------------------------------


@tasks.loop(minutes=1)
async def reminder_loop():
    now = datetime.now(TIMEZONE)

    if now.weekday() < REMINDER_DAY:
        return

    if (now.hour, now.minute) < (REMINDER_HOUR, REMINDER_MINUTE):
        return

    current_week = now.strftime("%G-W%V")

    if get_last_notified_week() == current_week:
        return

    channel = bot.get_channel(CHANNEL_ID)

    if channel is None:
        try:
            channel = await bot.fetch_channel(CHANNEL_ID)
        except discord.HTTPException:
            log.exception("Could not fetch reminder channel.")
            return

    if not hasattr(channel, "send"):
        log.error("Configured reminder channel cannot send messages.")
        return

    message = (
        f"<@&{ROLE_ID}> It's time to change the server icon!\n"
        "Upload a new icon using `/seticon`."
    )

    try:
        await channel.send(
            message,
            allowed_mentions=discord.AllowedMentions(
                users=False,
                roles=[discord.Object(id=ROLE_ID)],
                everyone=False,
            ),
        )

        mark_notified(current_week)

        log.info("Sent weekly icon reminder for %s", current_week)

    except discord.HTTPException:
        log.exception("Failed to send reminder.")


@reminder_loop.before_loop
async def before_reminder_loop():
    await bot.wait_until_ready()


# --------------------------------------------------
# Change server icon
# --------------------------------------------------


@bot.tree.command(
    name="seticon",
    description="Upload and set a new server icon.",
)
@app_commands.describe(image="The image to use as the new server icon.")
@app_commands.default_permissions(manage_guild=True)
async def seticon(
    interaction: discord.Interaction,
    image: discord.Attachment,
):
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True,
        )
        return

    if not interaction.permissions.manage_guild:
        await interaction.response.send_message(
            "You need the Manage Server permission.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)

    try:
        image_bytes = await image.read()

        await interaction.guild.edit(
            icon=image_bytes,
            reason=f"Server icon changed by {interaction.user}",
        )

        await interaction.followup.send(
            "✅ Server icon updated successfully!",
            ephemeral=True,
        )

        log.info(
            "Server icon updated in guild %s by %s",
            interaction.guild.id,
            interaction.user,
        )

    except discord.HTTPException as e:
        log.exception("Failed to update server icon.")

        await interaction.followup.send(
            f"❌ Discord rejected the icon update: {e}",
            ephemeral=True,
        )


# Test


@bot.tree.command(
    name="testreminder",
    description="Test the weekly server icon reminder.",
)
@app_commands.default_permissions(manage_guild=True)
async def testreminder(interaction: discord.Interaction):

    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used inside a server.",
            ephemeral=True,
        )
        return

    if not interaction.permissions.manage_guild:
        await interaction.response.send_message(
            "You need the Manage Server permission.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        f"<@&{ROLE_ID}> It's time to change the server icon!\n"
        "Upload a new icon using `/seticon`.",
        allowed_mentions=discord.AllowedMentions(
            users=False,
            roles=[discord.Object(id=ROLE_ID)],
            everyone=False,
        ),
    )


# --------------------------------------------------
# Run
# --------------------------------------------------

init_db()

bot.run(TOKEN)
