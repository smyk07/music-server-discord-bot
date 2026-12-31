import json
import logging
import os
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.embed import build_entity_embed, links_markdown
from db import ExchangeDB
from services.music_links import get_resolver, parse_music_url

log = logging.getLogger(__name__)

SUBMIT_DEADLINE_TEXT = "Monday 11:59 PM"
REVIEW_DEADLINE_TEXT = "Sunday 11:59 PM"
SUBMIT_LINK_HELP = (
    "Submit an album link from Spotify, Apple Music, or YouTube Music "
    "(YouTube Music album playlists look like `playlist?list=OLAK5uy_…`)."
)

def current_week(now: datetime) -> str:
    return now.strftime("%G-W%V")

def submission_artists(sub: dict) -> list[str]:
    try:
        artists = json.loads(sub.get("artists_json") or "[]")
    except (TypeError, ValueError):
        return []
    return [a for a in artists if isinstance(a, str)]

def submission_links(sub: dict) -> dict[str, str]:
    try:
        links = json.loads(sub.get("links_json") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(links, dict):
        return {}
    return {k: v for k, v in links.items() if isinstance(v, str)}

def album_details(sub: dict) -> str:
    title = sub.get("title")
    artists = submission_artists(sub)
    year = sub.get("year")
    links = submission_links(sub)

    header_parts = []
    if title:
        header_parts.append(f"**{title}**")
    if artists:
        header_parts.append(", ".join(artists))

    if header_parts:
        header = " — ".join(header_parts)
        if year:
            header = f"{header} ({year})"
    else:
        header = sub["url"]
    markdown = links_markdown(links)
    if markdown:
        return f"{header}\n{markdown}"
    return f"{header}\n{sub['url']}" if header_parts else sub["url"]

def build_pairs(user_ids: list[int]) -> list[tuple[int, int]]:
    ids = list(user_ids)
    random.shuffle(ids)
    pairs: list[tuple[int, int]] = []

    if len(ids) % 2 == 1 and len(ids) >= 3:
        a, b, c = ids[0], ids[1], ids[2]
        pairs.extend([(a, b), (b, c), (c, a)])
        ids = ids[3:]

    for i in range(0, len(ids) - 1, 2):
        x, y = ids[i], ids[i + 1]
        pairs.extend([(x, y), (y, x)])

    return pairs

class ExchangeCog(commands.Cog):
    simulate = app_commands.Group(
        name="exchange-simulate",
        description="Test / simulate the album exchange phases.",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(
        self,
        bot: commands.Bot,
        channel_id: int,
        role_id: int,
        mod_role_id: int,
        timezone: ZoneInfo,
    ):
        self.bot = bot
        self.channel_id = channel_id
        self.role_id = role_id
        self.mod_role_id = mod_role_id
        self.timezone = timezone
        self.db = ExchangeDB()
        self.resolver = get_resolver()

    async def cog_load(self):
        self.db.init_db()
        self.exchange_loop.start()

    async def cog_unload(self):
        self.exchange_loop.cancel()
        await self.resolver.close()

    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def parse_dt(self, value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=self.timezone)
        return dt.astimezone(self.timezone)

    def pairing_deadline(self, now: datetime, state: dict) -> datetime:
        week_monday = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        deadline = week_monday + timedelta(days=1)
        reminded = self.parse_dt(state.get("submit_reminded_at"))
        if reminded is not None:
            deadline = max(deadline, reminded + timedelta(hours=24))
        return deadline

    def is_mod(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None and any(
            role.id == self.mod_role_id for role in interaction.user.roles
        )

    async def get_channel(self):
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException:
                log.exception("Could not fetch exchange channel.")
                return None

        if not hasattr(channel, "send"):
            log.error("Configured exchange channel cannot send messages.")
            return None

        return channel

    def role_mentions(self) -> discord.AllowedMentions:
        return discord.AllowedMentions(
            users=False,
            roles=[discord.Object(id=self.role_id)],
            everyone=False,
        )

    def submit_message(self) -> str:
        return (
            f"<@&{self.role_id}> "
            "It's time to submit your album for this week's album exchange!\n"
            f"Use `/exchange-submit` with a Spotify link or YouTube playlist link "
            f"before {SUBMIT_DEADLINE_TEXT}."
        )

    def review_message(self) -> str:
        return (
            f"<@&{self.role_id}> "
            "It's time to review your album exchange pick!\n"
            f"Use `/exchange-review` before {REVIEW_DEADLINE_TEXT}."
        )

    async def do_submit_reminder(self, week: str, now: datetime) -> bool:
        channel = await self.get_channel()
        if channel is None:
            return False

        await channel.send(
            self.submit_message(),
            allowed_mentions=self.role_mentions(),
        )
        self.db.update_week(week, submit_reminded_at=now.isoformat())
        log.info("Sent album exchange submit reminder for %s", week)
        return True

    async def send_pairing_dm(
        self,
        member: discord.User | None,
        user_id: int,
        owner_id: int,
        owner_url: str,
        owner_sub: dict | None,
        week: str,
    ):
        album_text = (
            album_details(owner_sub) if owner_sub else owner_url
        )
        embed = discord.Embed(
            title=f"🎵 Album Exchange pairing — {week}",
            description=(
                "You've been paired with an anonymous member. "
                "Their identity will be revealed when reviews are published.\n"
                "Listen to their album, then post your review with "
                f"`/exchange-review` before {REVIEW_DEADLINE_TEXT}."
            ),
            colour=discord.Colour.blurple(),
        )
        embed.add_field(name="Album", value=album_text[:1024], inline=False)
        if owner_sub and owner_sub.get("cover_url"):
            embed.set_thumbnail(url=owner_sub["cover_url"])
        if owner_sub and owner_sub.get("notes"):
            embed.add_field(
                name="Note from submitter",
                value=owner_sub["notes"][:1024],
                inline=False,
            )

        if member is not None:
            try:
                await member.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
                return
            except discord.HTTPException:
                log.warning("Could not DM user %s, falling back to channel.", user_id)

        channel = await self.get_channel()
        if channel is not None:
            await channel.send(
                content=f"<@{user_id}>",
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )

    async def do_pairing(self, week: str, now: datetime) -> bool:
        submissions = self.db.get_submissions(week)
        self.db.update_week(week, paired_at=now.isoformat())

        if not submissions:
            log.info("No album exchange submissions for %s; nothing to pair.", week)
            return True

        if len(submissions) == 1:
            only = submissions[0]
            member = self.bot.get_user(only["user_id"])
            try:
                target = member or await self.bot.fetch_user(only["user_id"])
                await target.send(
                    f"🎵 **Album Exchange for {week}**\n\n"
                    "You were the only submission this week, so no pairing "
                    "could be made. You'll be able to submit again next Monday."
                )
            except discord.HTTPException:
                log.warning("Could not DM lone submitter %s.", only["user_id"])
            log.info("Only one album exchange submission for %s.", week)
            return True

        urls = {s["user_id"]: s["url"] for s in submissions}
        subs = {s["user_id"]: s for s in submissions}
        pairs = build_pairs([s["user_id"] for s in submissions])
        self.db.set_pairs(week, pairs)

        for reviewer_id, owner_id in pairs:
            member = self.bot.get_user(reviewer_id)
            if member is None:
                try:
                    member = await self.bot.fetch_user(reviewer_id)
                except discord.HTTPException:
                    member = None

            try:
                await self.send_pairing_dm(
                    member,
                    reviewer_id,
                    owner_id,
                    urls[owner_id],
                    subs.get(owner_id),
                    week,
                )
            except discord.HTTPException:
                log.exception(
                    "Failed to notify %s about pairing with %s.",
                    reviewer_id,
                    owner_id,
                )

        log.info(
            "Paired %s album exchange submissions for %s.",
            len(pairs),
            week,
        )
        return True

    async def do_review_reminder(self, week: str, now: datetime) -> bool:
        channel = await self.get_channel()
        if channel is None:
            return False

        await channel.send(
            self.review_message(),
            allowed_mentions=self.role_mentions(),
        )
        self.db.update_week(week, review_reminded_at=now.isoformat())
        log.info("Sent album exchange review reminder for %s", week)
        return True

    async def do_publish(self, week: str, now: datetime) -> bool:
        channel = await self.get_channel()
        if channel is None:
            return False

        reviews = self.db.get_reviews(week)

        if not reviews:
            if self.db.get_submissions(week):
                await channel.send(
                    f"The album exchange for **{week}** closed with no reviews submitted."
                )
            self.db.update_week(week, closed_at=now.isoformat())
            log.info("Closed album exchange for %s with no reviews.", week)
            return True

        mention_ids: set[int] = set()

        for review in reviews:
            owner_submission = self.db.get_submission(week, review["owner_id"])
            album_value = (
                album_details(owner_submission)
                if owner_submission
                else "(album no longer available)"
            )
            mention_ids.add(review["reviewer_id"])
            mention_ids.add(review["owner_id"])

            embed = discord.Embed(
                title=f"Album Exchange Review — {week}",
                description=review["body"],
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Reviewer",
                value=f"<@{review['reviewer_id']}>",
                inline=True,
            )
            embed.add_field(
                name="Submitter",
                value=f"<@{review['owner_id']}>",
                inline=True,
            )
            embed.add_field(
                name="Rating",
                value=f"{review['rating']}/10",
                inline=True,
            )
            embed.add_field(name="Album", value=album_value[:1024], inline=False)
            if owner_submission and owner_submission.get("cover_url"):
                embed.set_thumbnail(url=owner_submission["cover_url"])
            if owner_submission and owner_submission.get("notes"):
                embed.add_field(
                    name="Note from submitter",
                    value=owner_submission["notes"][:1024],
                    inline=False,
                )

            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    users=[discord.Object(id=i) for i in mention_ids],
                    roles=False,
                    everyone=False,
                ),
            )

        self.db.update_week(week, closed_at=now.isoformat())
        log.info("Published %s album exchange reviews for %s.", len(reviews), week)
        return True

    @tasks.loop(minutes=1)
    async def exchange_loop(self):
        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        state = self.db.get_week(week) or {}

        try:
            for old_week in self.db.get_unclosed_weeks_before(week):
                await self.do_publish(old_week, now)
                log.info("Closed previous album exchange week %s.", old_week)
        except discord.HTTPException:
            log.exception("Failed to publish album exchange reviews.")

        if not state.get("submit_reminded_at") and now.weekday() <= 4:
            try:
                if await self.do_submit_reminder(week, now):
                    state["submit_reminded_at"] = now.isoformat()
            except discord.HTTPException:
                log.exception("Failed to send album exchange submit reminder.")

        if (
            state.get("submit_reminded_at")
            and not state.get("paired_at")
            and now >= self.pairing_deadline(now, state)
        ):
            try:
                await self.do_pairing(week, now)
                state["paired_at"] = now.isoformat()
            except discord.HTTPException:
                log.exception("Failed to pair album exchange submissions.")

        if (
            state.get("paired_at")
            and not state.get("review_reminded_at")
            and now.weekday() == 6
        ):
            try:
                if await self.do_review_reminder(week, now):
                    state["review_reminded_at"] = now.isoformat()
            except discord.HTTPException:
                log.exception("Failed to send album exchange review reminder.")

    @exchange_loop.before_loop
    async def before_exchange_loop(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="exchange-submit",
        description="Submit your album for this week's album exchange.",
    )
    @app_commands.describe(
        url="Spotify, Apple Music, or YouTube Music album link.",
        notes="Optional note for the person paired with you.",
    )
    async def exchange_submit(
        self,
        interaction: discord.Interaction,
        url: str,
        notes: str | None = None,
    ):
        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        state = self.db.get_week(week) or {}

        if state.get("paired_at") or now >= self.pairing_deadline(now, state):
            await interaction.response.send_message(
                "Submissions are closed for this week. They open again on "
                "Monday 12:00 AM.",
                ephemeral=True,
            )
            return

        parsed = parse_music_url(url)
        if parsed is None or parsed.kind != "album":
            await interaction.response.send_message(
                SUBMIT_LINK_HELP,
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        entity = await self.resolver.resolve(url)
        if entity is None or entity.kind != "album":
            await interaction.followup.send(
                "Couldn't resolve that album link. Check the link and try "
                "again.",
                ephemeral=True,
            )
            return

        existing = self.db.get_submission(week, interaction.user.id)
        note_value = notes.strip() if notes and notes.strip() else None
        if note_value is None and existing:
            note_value = existing.get("notes")
        self.db.add_submission(
            week,
            interaction.user.id,
            parsed.url,
            now.isoformat(),
            title=entity.title,
            artists=entity.artists,
            year=entity.year,
            cover_url=entity.cover_url,
            links=entity.links,
            notes=note_value,
        )

        verb = "updated" if existing else "submitted"
        embed = build_entity_embed(entity)
        if note_value:
            embed.add_field(
                name="Your note", value=note_value[:1024], inline=False
            )
        await interaction.followup.send(
            content=(
                f"✅ Album {verb} for {week}. If this isn't the right "
                "edition, submit a different link (you can change it until "
                f"{SUBMIT_DEADLINE_TEXT})."
            ),
            embed=embed,
            ephemeral=True,
        )

    @app_commands.command(
        name="exchange-withdraw",
        description="Withdraw your album exchange submission for this week.",
    )
    async def exchange_withdraw(self, interaction: discord.Interaction):
        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        state = self.db.get_week(week) or {}

        if state.get("paired_at") or now >= self.pairing_deadline(now, state):
            await interaction.response.send_message(
                "Submissions are closed for this week, so you can't withdraw.",
                ephemeral=True,
            )
            return

        submission = self.db.get_submission(week, interaction.user.id)
        if not submission or not self.db.remove_submission(
            week, interaction.user.id
        ):
            await interaction.response.send_message(
                "You don't have a submission for this week.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=f"Album Exchange withdrawal — {week}",
            description="Your submission for this week has been withdrawn.",
            colour=discord.Colour.blurple(),
        )
        embed.add_field(
            name="Album",
            value=album_details(submission)[:1024],
            inline=False,
        )
        if submission.get("cover_url"):
            embed.set_thumbnail(url=submission["cover_url"])

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="exchange-review",
        description="Submit your review for your album exchange partner.",
    )
    @app_commands.describe(
        rating="Your rating from 1 to 10.",
        review="Your review of the album.",
    )
    async def exchange_review(
        self,
        interaction: discord.Interaction,
        rating: app_commands.Range[int, 1, 10],
        review: str,
    ):
        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        state = self.db.get_week(week) or {}

        pair = self.db.get_pair_for_reviewer(week, interaction.user.id)
        if pair is None:
            prev_week = current_week(now - timedelta(days=now.weekday() + 1))
            late = self.db.get_pair_for_reviewer(prev_week, interaction.user.id)
            await interaction.response.send_message(
                "Last week's reviews are closed (they were posted Monday 12:00 AM)."
                if late
                else "You don't have an album exchange pairing for this week.",
                ephemeral=True,
            )
            return

        if state.get("closed_at") is not None:
            await interaction.response.send_message(
                "Reviews are closed for this week.",
                ephemeral=True,
            )
            return

        existing = self.db.get_review(week, interaction.user.id)
        self.db.save_review(
            week,
            interaction.user.id,
            pair["owner_id"],
            rating,
            review,
            now.isoformat(),
        )

        verb = "updated" if existing else "submitted"

        owner_submission = self.db.get_submission(week, pair["owner_id"])
        album = (
            album_details(owner_submission)
            if owner_submission
            else "(album no longer available)"
        )
        embed = discord.Embed(
            title=f"Review {verb} — {week}",
            description=(
                f"All reviews will be posted in the channel after "
                f"{REVIEW_DEADLINE_TEXT}. You can update it until then."
            ),
            colour=discord.Colour.blurple(),
        )
        embed.add_field(name="Album", value=album[:1024], inline=False)
        embed.add_field(
            name="Rating", value=f"{rating}/10", inline=True
        )
        embed.add_field(
            name="Review", value=review[:1024], inline=False
        )
        if owner_submission and owner_submission.get("notes"):
            embed.add_field(
                name="Note from submitter",
                value=owner_submission["notes"][:1024],
                inline=False,
            )
        if owner_submission and owner_submission.get("cover_url"):
            embed.set_thumbnail(url=owner_submission["cover_url"])

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(
        name="exchange-status",
        description="Check your album exchange submission, pairing and review.",
    )
    async def exchange_status(self, interaction: discord.Interaction):
        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)

        submission = self.db.get_submission(week, interaction.user.id)
        pair = self.db.get_pair_for_reviewer(week, interaction.user.id)
        review = self.db.get_review(week, interaction.user.id)

        embed = discord.Embed(
            title=f"Album Exchange status — {week}",
            colour=discord.Colour.blurple(),
        )

        if submission:
            embed.add_field(
                name="Submission",
                value=album_details(submission)[:1024],
                inline=False,
            )
            if submission.get("cover_url"):
                embed.set_thumbnail(url=submission["cover_url"])
            if submission.get("notes"):
                embed.add_field(
                    name="Your note",
                    value=submission["notes"][:1024],
                    inline=False,
                )
        else:
            embed.add_field(name="Submission", value="None", inline=False)

        if pair:
            owner_submission = self.db.get_submission(week, pair["owner_id"])
            album = (
                album_details(owner_submission)
                if owner_submission
                else "(unknown)"
            )
            if owner_submission and owner_submission.get("notes"):
                album = (
                    f"{album}\n**Note from submitter:** "
                    f"{owner_submission['notes']}"
                )
            embed.add_field(
                name="Paired with",
                value=f"Anonymous partner\n{album}"[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name="Paired with", value="Not paired yet", inline=False
            )

        if review:
            embed.add_field(
                name="Review",
                value=f"Submitted ({review['rating']}/10)",
                inline=False,
            )
        else:
            embed.add_field(name="Review", value="Not submitted", inline=False)

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def simulate_guard(self, interaction: discord.Interaction) -> bool:
        if not self.is_mod(interaction):
            await interaction.response.send_message(
                "You need the Moderator role to use this command.",
                ephemeral=True,
            )
            return False
        return True

    @simulate.command(
        name="submit-reminder",
        description="Simulate the Monday submit reminder now.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def simulate_submit_reminder(self, interaction: discord.Interaction):
        if not await self.simulate_guard(interaction):
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        await interaction.response.defer(ephemeral=True)
        ok = await self.do_submit_reminder(week, now)
        await interaction.followup.send(
            f"Simulated submit reminder for {week}."
            if ok
            else "Failed to send reminder (channel not available).",
            ephemeral=True,
        )

    @simulate.command(
        name="pair",
        description="Simulate Tuesday pairing and DMs for the current week.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def simulate_pair(self, interaction: discord.Interaction):
        if not await self.simulate_guard(interaction):
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        await interaction.response.defer(ephemeral=True)
        await self.do_pairing(week, now)
        pairs = self.db.get_pairs(week)
        await interaction.followup.send(
            f"Simulated pairing for {week}: {len(pairs)} directed pairs.",
            ephemeral=True,
        )

    @simulate.command(
        name="review-reminder",
        description="Simulate the Sunday review reminder now.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def simulate_review_reminder(self, interaction: discord.Interaction):
        if not await self.simulate_guard(interaction):
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        await interaction.response.defer(ephemeral=True)
        ok = await self.do_review_reminder(week, now)
        await interaction.followup.send(
            f"Simulated review reminder for {week}."
            if ok
            else "Failed to send reminder (channel not available).",
            ephemeral=True,
        )

    @simulate.command(
        name="publish",
        description="Simulate publishing all reviews for the current week.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def simulate_publish(self, interaction: discord.Interaction):
        if not await self.simulate_guard(interaction):
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        await interaction.response.defer(ephemeral=True)
        ok = await self.do_publish(week, now)
        await interaction.followup.send(
            f"Simulated publishing reviews for {week}."
            if ok
            else "Failed to publish (channel not available).",
            ephemeral=True,
        )

    @simulate.command(
        name="fake-submission",
        description="Insert a fake submission for a member (for testing).",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        member="Member to add a fake submission for.",
        url="Spotify, Apple Music, or YouTube Music album link.",
        notes="Optional note for the paired member.",
    )
    async def simulate_fake_submission(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        url: str,
        notes: str | None = None,
    ):
        if not await self.simulate_guard(interaction):
            return

        parsed = parse_music_url(url)
        if parsed is None or parsed.kind != "album":
            await interaction.response.send_message(
                SUBMIT_LINK_HELP, ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        entity = await self.resolver.resolve(url)
        if entity is None or entity.kind != "album":
            await interaction.followup.send(
                "Couldn't resolve that album link.", ephemeral=True
            )
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        self.db.add_submission(
            week,
            member.id,
            parsed.url,
            now.isoformat(),
            title=entity.title,
            artists=entity.artists,
            year=entity.year,
            cover_url=entity.cover_url,
            links=entity.links,
            notes=notes.strip() if notes and notes.strip() else None,
        )
        await interaction.followup.send(
            f"Added fake submission for {member.mention} in {week}: "
            f"{entity.title}.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @simulate.command(
        name="resolve",
        description="Resolve a music link through the link library (test).",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        url="Album, track or artist link."
    )
    async def simulate_resolve(
        self,
        interaction: discord.Interaction,
        url: str,
    ):
        if not await self.simulate_guard(interaction):
            return

        parsed = parse_music_url(url)
        if parsed is None:
            await interaction.response.send_message(
                "Unsupported link.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        entity = await self.resolver.resolve(url)
        if entity is None:
            await interaction.followup.send(
                "Couldn't resolve that link.", ephemeral=True
            )
            return

        await interaction.followup.send(
            embed=build_entity_embed(entity),
            ephemeral=True,
        )

    @simulate.command(
        name="fake-review",
        description="Insert a fake review for a paired member (for testing).",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        member="Paired member whose review to fake.",
        rating="Rating from 1 to 10.",
        review="Review body.",
    )
    async def simulate_fake_review(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        rating: app_commands.Range[int, 1, 10],
        review: str,
    ):
        if not await self.simulate_guard(interaction):
            return

        now = self.now()
        week = current_week(now)
        self.db.ensure_week(week)
        pair = self.db.get_pair_for_reviewer(week, member.id)
        if pair is None:
            await interaction.response.send_message(
                f"{member.mention} has no pairing for {week}. "
                "Run `/exchange-simulate pair` first.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        self.db.save_review(
            week, member.id, pair["owner_id"], rating, review, now.isoformat()
        )
        await interaction.response.send_message(
            f"Added fake review from {member.mention} for {week}.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @simulate.command(
        name="reset-week",
        description="Clear all album exchange data for the current week.",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def simulate_reset_week(self, interaction: discord.Interaction):
        if not await self.simulate_guard(interaction):
            return

        week = current_week(self.now())
        self.db.reset_week(week)
        await interaction.response.send_message(
            f"Cleared all album exchange data for {week}.",
            ephemeral=True,
        )

async def setup(bot: commands.Bot):
    await bot.add_cog(
        ExchangeCog(
            bot=bot,
            channel_id=int(os.getenv("EXCHANGE_CHANNEL_ID", "1585592489669034074")),
            role_id=int(os.getenv("EXCHANGE_ROLE_ID", "1585592644904689684")),
            mod_role_id=int(os.environ["MOD_ROLE_ID"]),
            timezone=ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata")),
        )
    )
