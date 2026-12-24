import logging

import discord
from discord import app_commands
from discord.ext import commands

from services.music_links import (
    PLATFORM_LABELS,
    PLATFORMS,
    MusicEntity,
    get_resolver,
    parse_music_url,
)

log = logging.getLogger(__name__)

def links_markdown(links: dict[str, str]) -> str:
    parts = []
    for platform in PLATFORMS:
        url = links.get(platform)
        if url:
            parts.append(f"[{PLATFORM_LABELS[platform]}]({url})")
    return " · ".join(parts)

def build_entity_embed(entity: MusicEntity) -> discord.Embed:
    embed = discord.Embed(
        title=entity.title or "Unknown",
        colour=discord.Colour.blurple(),
    )

    if entity.cover_url:
        embed.set_thumbnail(url=entity.cover_url)

    artists = ", ".join(entity.artists) if entity.artists else "—"
    embed.add_field(
        name="Artist" if entity.kind == "artist" else "Artists",
        value=artists[:1024],
        inline=True,
    )
    embed.add_field(
        name="Year",
        value=str(entity.year) if entity.year else "—",
        inline=True,
    )
    embed.add_field(
        name="Links",
        value=(links_markdown(entity.links) or "—")[:1024],
        inline=False,
    )

    footer = [
        entity.kind.capitalize(),
        f"via {PLATFORM_LABELS.get(entity.source, entity.source)}",
    ]
    fuzzy = [
        PLATFORM_LABELS.get(platform, platform)
        for platform, confidence in entity.confidence.items()
        if confidence == "title_match"
    ]
    if fuzzy:
        footer.append("title-matched: " + ", ".join(fuzzy))
    embed.set_footer(text=" · ".join(footer)[:2048])

    return embed

class EmbedCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.resolver = get_resolver()

    async def cog_unload(self):
        await self.resolver.close()

    @app_commands.command(
        name="embed",
        description=(
            "Turn a Spotify, Apple Music or YouTube Music link into an embed."
        ),
    )
    @app_commands.describe(
        url="Album, track or artist link from Spotify, Apple Music or YouTube Music."
    )
    async def embed(self, interaction: discord.Interaction, url: str):
        parsed = parse_music_url(url)
        if parsed is None:
            await interaction.response.send_message(
                "Unsupported link. Send a Spotify, Apple Music or YouTube "
                "Music link (album, track or artist). Note: arbitrary "
                "YouTube playlists aren't supported — use an album playlist.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        entity = await self.resolver.resolve(url)
        if entity is None:
            await interaction.followup.send(
                "Couldn't resolve that link. It may be unavailable on the "
                "other platforms or the lookup failed.",
                ephemeral=True,
            )
            return

        embed = build_entity_embed(entity)

        if parsed.platform != entity.source:
            log.info(
                "Resolved %s link as %s (%s) via %s",
                parsed.platform,
                entity.title,
                entity.kind,
                entity.source,
            )

        await interaction.followup.send(embed=embed)

async def setup(bot: commands.Bot):
    await bot.add_cog(EmbedCog(bot))
