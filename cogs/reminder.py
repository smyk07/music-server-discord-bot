import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from db import ReminderDB


log = logging.getLogger(__name__)


class ReminderCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        db_path: str,
        channel_id: int,
        role_id: int,
        timezone: ZoneInfo,
        reminder_day: int = 3,
        reminder_hour: int = 10,
        reminder_minute: int = 0,
    ):
        self.bot = bot
        self.channel_id = channel_id
        self.role_id = role_id
        self.timezone = timezone

        self.reminder_day = reminder_day
        self.reminder_hour = reminder_hour
        self.reminder_minute = reminder_minute

        self.db = ReminderDB(db_path)

    async def cog_load(self):
        self.db.init_db()
        self.reminder_loop.start()

    async def cog_unload(self):
        self.reminder_loop.cancel()

    def reminder_message(self) -> str:
        return (
            f"<@&{self.role_id}> "
            "It's time to change the server icon!\n"
            "Upload a new icon using `/seticon`."
        )

    def allowed_mentions(self):
        return discord.AllowedMentions(
            users=False,
            roles=[discord.Object(id=self.role_id)],
            everyone=False,
        )

    async def send_reminder(self):
        channel = self.bot.get_channel(self.channel_id)

        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException:
                log.exception("Could not fetch reminder channel.")
                return False

        if not hasattr(channel, "send"):
            log.error("Configured channel cannot send messages.")
            return False

        await channel.send(
            self.reminder_message(),
            allowed_mentions=self.allowed_mentions(),
        )

        return True

    def is_mod(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and any(
            role.id == self.role_id for role in interaction.user.roles
        )

    @tasks.loop(minutes=1)
    async def reminder_loop(self):
        now = datetime.now(self.timezone)

        # Wait until the configured weekday.
        # Monday = 0, Thursday = 3.
        if now.weekday() < self.reminder_day:
            return

        if (now.hour, now.minute) < (
            self.reminder_hour,
            self.reminder_minute,
        ):
            return

        current_week = now.strftime("%G-W%V")

        if self.db.get_last_notified_week() == current_week:
            return

        try:
            sent = await self.send_reminder()

            if sent:
                self.db.mark_notified(current_week)
                log.info(
                    "Sent weekly icon reminder for %s",
                    current_week,
                )

        except discord.HTTPException:
            log.exception("Failed to send reminder.")

    @reminder_loop.before_loop
    async def before_reminder_loop(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="testreminder",
        description="Test the weekly server icon reminder.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def testreminder(
        self,
        interaction: discord.Interaction,
    ):
        if not self.is_mod(interaction):
            await interaction.response.send_message(
                "You need the Moderator role to use this command.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            self.reminder_message(),
            allowed_mentions=self.allowed_mentions(),
        )


async def setup(bot: commands.Bot):
    import os

    await bot.add_cog(
        ReminderCog(
            bot=bot,
            db_path="data/reminders.db",
            channel_id=int(os.environ["REMINDER_CHANNEL_ID"]),
            role_id=int(os.environ["MOD_ROLE_ID"]),
            timezone=ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata")),
            reminder_day=int(os.getenv("REMINDER_DAY", "3")),
            reminder_hour=int(os.getenv("REMINDER_HOUR", "10")),
            reminder_minute=int(os.getenv("REMINDER_MINUTE", "0")),
        )
    )
