import logging

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)


class SetIconCog(commands.Cog):
    def __init__(self, bot: commands.Bot, mod_role_id: int):
        self.bot = bot
        self.mod_role_id = mod_role_id

    def is_mod(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and any(
            role.id == self.mod_role_id for role in interaction.user.roles
        )

    @app_commands.command(
        name="seticon",
        description="Upload and set a new server icon.",
    )
    @app_commands.describe(image="The image to use as the new server icon.")
    @app_commands.default_permissions(manage_guild=True)
    async def seticon(
        self,
        interaction: discord.Interaction,
        image: discord.Attachment,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        if not self.is_mod(interaction):
            await interaction.response.send_message(
                "You need the Moderator role to use this command.",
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


async def setup(bot: commands.Bot):
    import os

    await bot.add_cog(
        SetIconCog(
            bot=bot,
            mod_role_id=int(os.environ["MOD_ROLE_ID"]),
        )
    )
