
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from html import unescape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp

from db.link_cache import (
    ENTITY_TTL,
    LOOKUP_TTL,
    SEARCH_TTL,
    LinkCache,
)

try:
    from ytmusicapi import YTMusic
except ImportError:
    YTMusic = None

log = logging.getLogger(__name__)

PLATFORM_LABELS = {
    "spotify": "Spotify",
    "apple_music": "Apple Music",
    "youtube": "YouTube Music",
}

PLATFORMS = ("spotify", "apple_music", "youtube")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

@dataclass
class ParsedLink:
    platform: str
    kind: str
    id: str
    url: str
    country: str | None = None

_SPOTIFY_RE = re.compile(r"/(album|track|artist)/([A-Za-z0-9]+)")

def _clean_apple_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    kept = [
        (k, v)
        for k, values in query.items()
        for v in values
        if k not in ("uo", "app")
    ]
    return urlunparse(
        (
            parsed.scheme or "https",
            parsed.netloc or "music.apple.com",
            parsed.path,
            "",
            urlencode(kept),
            "",
        )
    )

def parse_music_url(url: str) -> ParsedLink | None:
    url = (url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")

    if host == "open.spotify.com":
        match = _SPOTIFY_RE.search(parsed.path)
        if not match:
            return None
        kind, spotify_id = match.group(1), match.group(2)
        clean = f"https://open.spotify.com/{kind}/{spotify_id}"
        return ParsedLink("spotify", kind, spotify_id, clean)

    if host in ("music.apple.com", "itunes.apple.com", "geo.music.apple.com"):
        segments = [s for s in parsed.path.split("/") if s]
        country = None
        if segments and re.fullmatch(r"[A-Za-z]{2}", segments[0]):
            country = segments.pop(0).lower()

        kind = None
        if segments:
            head = segments[0].lower()
            kind = {
                "album": "album",
                "song": "track",
                "artist": "artist",
            }.get(head)

        ident = next(
            (s for s in reversed(segments) if s.isdigit()), None
        )
        if kind is None or ident is None:
            return None

        query = parse_qs(parsed.query)
        if kind == "album" and "i" in query and query["i"][0].isdigit():
            kind = "track"
            ident = query["i"][0]

        clean = _clean_apple_url(url)
        return ParsedLink(
            "apple_music", kind, ident, clean, country=country or "us"
        )

    if host in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        query = parse_qs(parsed.query)

        if host == "youtu.be":
            video_id = parsed.path.strip("/").split("/")[0]
            if video_id:
                return ParsedLink(
                    "youtube",
                    "track",
                    video_id,
                    f"https://www.youtube.com/watch?v={video_id}",
                )
            return None

        path = parsed.path.rstrip("/")

        if path == "/playlist" or (path in ("/watch", "/browse") and "list" in query):
            playlist_id = (query.get("list") or [None])[0]
            if not playlist_id:
                return None
            if playlist_id.startswith("OLAK5uy_"):
                return ParsedLink(
                    "youtube",
                    "album",
                    playlist_id,
                    f"https://music.youtube.com/playlist?list={playlist_id}",
                )
            return None

        if path == "/watch" and "v" in query:
            video_id = query["v"][0]
            return ParsedLink(
                "youtube",
                "track",
                video_id,
                f"https://www.youtube.com/watch?v={video_id}",
            )

        if path.startswith("/channel/"):
            channel_id = path.split("/channel/", 1)[1].split("/")[0]
            if channel_id:
                return ParsedLink(
                    "youtube",
                    "artist",
                    channel_id,
                    f"https://music.youtube.com/channel/{channel_id}",
                )

    return None

@dataclass
class MusicEntity:
    kind: str
    source: str
    source_url: str
    title: str
    artists: list[str] = field(default_factory=list)
    year: int | None = None
    cover_url: str | None = None
    track_count: int | None = None
    duration_ms: int | None = None
    links: dict[str, str] = field(default_factory=dict)
    confidence: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

_FEAT_RE = re.compile(r"\s*[\(\[][^\)\]]*(feat\.?|ft\.?|with )[^\)\]]*[\)\]]", re.I)
_BRACKET_RE = re.compile(r"\s*[\(\[\{].*?[\)\]\}]")

def _norm_full(text: str) -> str:
    text = unescape(text or "").lower()
    text = _FEAT_RE.sub(" ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()

def _norm_base(text: str) -> str:
    text = unescape(text or "").lower()
    text = _BRACKET_RE.sub(" ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()

def _title_score(source_title: str, cand_title: str) -> tuple[float, bool]:
    a_full, b_full = _norm_full(source_title), _norm_full(cand_title)
    a_base, b_base = _norm_base(source_title), _norm_base(cand_title)
    if not a_full or not b_full:
        return 0.0, False
    if a_full == b_full:
        return 1.0, True

    full = SequenceMatcher(None, a_full, b_full).ratio()
    if a_full in b_full or b_full in a_full:
        full = max(full, 0.92)

    base = 0.0
    if a_base and b_base:
        if a_base == b_base:
            base = 0.9
        else:
            base = SequenceMatcher(None, a_base, b_base).ratio() * 0.9
            if a_base in b_base or b_base in a_base:
                base = max(base, 0.85)

    return max(full, base), False

def _split_artists(text: str) -> list[str]:
    if not text:
        return []
    parts = re.split(r",|&| feat\.? | ft\.? | x ", text, flags=re.I)
    return [p.strip() for p in parts if p and p.strip()]

def _artist_score(source_artists: list[str], cand_artists: list[str]) -> float:
    src = [_norm_base(a) for a in source_artists if _norm_base(a)]
    cand = [_norm_base(a) for a in cand_artists if _norm_base(a)]
    if not src or not cand:
        return 0.5
    for a in src:
        for b in cand:
            if a == b or a in b or b in a:
                return 1.0
    return max(SequenceMatcher(None, a, b).ratio() for a in src for b in cand)

def match_candidate(
    entity: MusicEntity, cand: dict[str, Any]
) -> tuple[float, str]:
    kind = entity.kind
    ts, exact_title = _title_score(entity.title, cand.get("title", ""))

    if kind == "artist":
        if ts < 0.84:
            return 0.0, ""
        return ts, ("exact" if exact_title else "title_match")

    artist_score = _artist_score(entity.artists, cand.get("artists") or [])
    score = 0.55 * ts + 0.35 * artist_score
    penalised = False

    cand_year = cand.get("year")
    if entity.year and cand_year:
        diff = abs(entity.year - cand_year)
        if diff == 0:
            score += 0.07
        elif diff <= 1:
            score += 0.04
        elif diff > 3:
            score -= 0.10
            penalised = True

    if kind == "album" and entity.track_count and cand.get("track_count"):
        diff = abs(entity.track_count - cand["track_count"])
        if diff == 0:
            score += 0.08
        elif diff <= 1:
            score += 0.03
        else:
            score -= 0.06
            penalised = True

    if kind == "track" and entity.duration_ms and cand.get("duration_ms"):
        diff = abs(entity.duration_ms - cand["duration_ms"])
        if diff <= 2500:
            score += 0.08
        elif diff > 15000:
            score -= 0.12
            penalised = True

    if ts < 0.75 or artist_score < 0.5:
        return 0.0, ""
    score = max(0.0, min(score, 1.0))
    if score < 0.78:
        return 0.0, ""

    exact = exact_title and artist_score >= 0.99 and not penalised
    return score, ("exact" if exact else "title_match")

def _year(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    match = re.search(r"(19|20)\d{2}", str(value))
    return int(match.group(0)) if match else None

def _parse_duration(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text) * 1000 if len(text) <= 3 else int(text)
    parts = text.split(":")
    try:
        parts = [int(p) for p in parts]
    except ValueError:
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds * 1000

def _pick_thumb(thumbnails: list[dict[str, Any]] | None, target: int = 226) -> str | None:
    if not thumbnails:
        return None
    best = None
    best_diff = None
    for thumb in thumbnails:
        url = thumb.get("url")
        if not url:
            continue
        width = thumb.get("width") or thumb.get("maxWidth") or target
        diff = abs(int(width) - target)
        if best_diff is None or diff < best_diff:
            best, best_diff = url, diff
    return best

def _apple_cover(url: str | None) -> str | None:
    if not url:
        return None
    return url.replace("100x100bb", "300x300bb")

class MusicLinkResolver:
    def __init__(self, cache: LinkCache | None = None):
        self.cache = cache or LinkCache()
        self.cache.init_db()

        self._session: aiohttp.ClientSession | None = None
        self._yt: Any = None
        self._yt_failed = False
        self._scraper: Any = None
        self._scraper_failed = False
        self._scraper_lock = asyncio.Lock()
        self._resolve_cache: dict[str, tuple[float, MusicEntity]] = {}

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12),
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        if self._scraper is not None:
            closer = getattr(self._scraper, "close", None)
            if closer is not None:
                try:
                    await asyncio.to_thread(closer)
                except Exception:
                    pass
            self._scraper = None

    def _get_scraper(self):
        if self._scraper is not None or self._scraper_failed:
            return self._scraper
        try:
            from spotify_scraper import SpotifyClient

            self._scraper = SpotifyClient()
        except Exception:
            self._scraper_failed = True
            log.warning(
                "spotifyscraper is not available; Spotify lookups disabled."
            )
        return self._scraper

    def _get_yt(self):
        if self._yt is not None or self._yt_failed or YTMusic is None:
            return self._yt
        try:
            self._yt = YTMusic()
        except Exception:
            self._yt_failed = True
            log.exception("Could not initialise ytmusicapi client.")
        return self._yt

    async def resolve(self, url: str) -> MusicEntity | None:
        parsed = parse_music_url(url)
        if parsed is None:
            return None

        cached = self._resolve_cache.get(parsed.url)
        if cached and cached[0] > time.monotonic():
            return MusicEntity(**cached[1].to_dict())

        stored = self.cache.get_entity(parsed.url, ttl=ENTITY_TTL)
        if stored is not None:
            try:
                entity = MusicEntity(**stored)
            except TypeError:
                entity = None
            if entity is not None:
                self._remember(parsed.url, entity)
                return MusicEntity(**entity.to_dict())

        entity = await self._fetch_source(parsed)
        if entity is None:
            return None

        failed = False
        for platform in PLATFORMS:
            if platform == entity.source or platform in entity.links:
                continue
            try:
                await self._search_platform(platform, entity)
            except Exception:
                failed = True
                log.exception(
                    "Failed to resolve %s link for %r (%s).",
                    platform,
                    entity.title,
                    entity.kind,
                )

        if not failed:
            self.cache.set_entity(parsed.url, entity.to_dict())
        self._remember(parsed.url, entity)
        return entity

    def _remember(self, url: str, entity: MusicEntity):
        if len(self._resolve_cache) > 500:
            self._resolve_cache.clear()
        self._resolve_cache[url] = (
            time.monotonic() + 3600,
            MusicEntity(**entity.to_dict()),
        )

    async def resolve_album(self, url: str) -> MusicEntity | None:
        entity = await self.resolve(url)
        if entity is None or entity.kind != "album":
            return None
        return entity

    async def _fetch_source(self, parsed: ParsedLink) -> MusicEntity | None:
        try:
            if parsed.platform == "spotify":
                return await self._fetch_spotify(parsed)
            if parsed.platform == "apple_music":
                return await self._fetch_apple(parsed)
            if parsed.platform == "youtube":
                return await self._fetch_youtube(parsed)
        except Exception:
            log.exception(
                "Failed to fetch %s metadata for %s",
                parsed.platform,
                parsed.url,
            )
        return None

    @staticmethod
    def _api_key(prefix: str, path: str, params: dict[str, Any] | None) -> str:
        items = sorted((params or {}).items())
        return f"{prefix}:{path}?{urlencode(items)}"

    async def _fetch_spotify(self, parsed: ParsedLink) -> MusicEntity | None:
        entity = await self._fetch_spotify_scraper(parsed)
        if entity is not None:
            return entity

        return await self._fetch_spotify_public(parsed)

    async def _fetch_spotify_scraper(
        self, parsed: ParsedLink
    ) -> MusicEntity | None:
        client = self._get_scraper()
        if client is None or parsed.kind == "artist":
            return None

        def work() -> MusicEntity:
            if parsed.kind == "album":
                album = client.get_album(parsed.id)
                artists = [a.name for a in album.artists if a.name]
                images = [
                    {"url": im.url, "width": im.width}
                    for im in (album.images or [])
                ]
                link = album.url or (
                    f"https://open.spotify.com/album/{parsed.id}"
                )
                release = album.release_date
                return MusicEntity(
                    kind="album",
                    source="spotify",
                    source_url=link,
                    title=album.name or "",
                    artists=artists,
                    year=release.year if release else None,
                    cover_url=_pick_thumb(images),
                    track_count=album.total_tracks,
                    links={"spotify": link},
                    confidence={"spotify": "exact"},
                )

            track = client.get_track(parsed.id)
            artists = [a.name for a in track.artists if a.name]
            images = [
                {"url": im.url, "width": im.width}
                for im in (track.images or [])
            ]
            if not images and track.album is not None:
                images = [
                    {"url": im.url, "width": im.width}
                    for im in (track.album.images or [])
                ]
            link = track.url or (
                f"https://open.spotify.com/track/{parsed.id}"
            )
            release = track.release_date
            return MusicEntity(
                kind="track",
                source="spotify",
                source_url=link,
                title=track.name or "",
                artists=artists,
                year=release.year if release else None,
                cover_url=_pick_thumb(images),
                duration_ms=track.duration_ms,
                links={"spotify": link},
                confidence={"spotify": "exact"},
            )

        try:
            async with self._scraper_lock:
                return await asyncio.to_thread(work)
        except Exception:
            log.warning(
                "SpotifyScraper failed for %s; using public embed fallback.",
                parsed.url,
            )
            return None

    async def _spotify_oembed(self, url: str) -> dict[str, Any] | None:
        session = self._get_session()
        try:
            async with session.get(
                "https://open.spotify.com/oembed",
                params={"url": url},
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json()
                return {
                    "title": data.get("title"),
                    "thumbnail_url": data.get("thumbnail_url"),
                }
        except Exception:
            log.debug("Spotify oEmbed failed for %s", url)
            return None

    async def _spotify_embed_entity(
        self, kind: str, spotify_id: str
    ) -> dict[str, Any] | None:
        session = self._get_session()
        try:
            async with session.get(
                f"https://open.spotify.com/embed/{kind}/{spotify_id}"
            ) as response:
                if response.status != 200:
                    return None
                html = await response.text()
        except Exception:
            log.debug("Spotify embed fetch failed for %s/%s", kind, spotify_id)
            return None

        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
            html,
            re.S,
        )
        if not match:
            return None
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            return None
        return (
            data.get("props", {})
            .get("pageProps", {})
            .get("state", {})
            .get("data", {})
            .get("entity")
        )

    async def _fetch_spotify_public(
        self, parsed: ParsedLink
    ) -> MusicEntity | None:
        if parsed.kind == "artist":
            return None

        url = f"https://open.spotify.com/{parsed.kind}/{parsed.id}"
        oembed = await self._spotify_oembed(url) or {}
        embed = await self._spotify_embed_entity(parsed.kind, parsed.id) or {}

        title = embed.get("name") or embed.get("title") or oembed.get("title")
        cover = oembed.get("thumbnail_url")
        artists: list[str] = []
        year = None
        track_count = None
        duration_ms = None

        if parsed.kind == "album":
            subtitle = embed.get("subtitle") or ""
            artists = _split_artists(subtitle)
            track_list = embed.get("trackList") or []
            track_count = len(track_list) or None
            if not cover:
                images = (embed.get("visualIdentity") or {}).get("image") or []
                cover = _pick_thumb(images)
        elif parsed.kind == "track":
            artists = [
                a.get("name")
                for a in embed.get("artists", [])
                if a.get("name")
            ]
            release = embed.get("releaseDate")
            if isinstance(release, dict):
                year = _year(release.get("isoString"))
            else:
                year = _year(release)
            duration_ms = _parse_duration(embed.get("duration"))

        if not title:
            return None

        return MusicEntity(
            kind=parsed.kind,
            source="spotify",
            source_url=url,
            title=title,
            artists=artists,
            year=year,
            cover_url=cover,
            track_count=track_count,
            duration_ms=duration_ms,
            links={"spotify": url},
            confidence={"spotify": "exact"},
        )

    async def _itunes(
        self, path: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        key = self._api_key("itunes", path, params)
        cached = self.cache.get_api(key)
        if cached is not None:
            return cached

        session = self._get_session()
        try:
            async with session.get(
                "https://itunes.apple.com" + path, params=params
            ) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
        except Exception:
            log.exception("iTunes request failed: %s %s", path, params)
            return None

        ttl = SEARCH_TTL if path == "/search" else LOOKUP_TTL
        self.cache.set_api(key, data, ttl)
        return data

    async def _fetch_apple(self, parsed: ParsedLink) -> MusicEntity | None:
        country = parsed.country or "us"

        if parsed.kind == "artist":
            data = await self._itunes(
                "/lookup",
                {
                    "id": parsed.id,
                    "entity": "album",
                    "country": country,
                    "limit": 200,
                },
            )
            results = (data or {}).get("results", [])
            artist = next(
                (r for r in results if r.get("wrapperType") == "artist"), None
            )
            if not artist:
                return None
            albums = [
                r for r in results if r.get("wrapperType") == "collection"
            ]
            years = [
                year
                for year in (_year(r.get("releaseDate")) for r in albums)
                if year
            ]
            link = _clean_apple_url(
                artist.get("artistLinkUrl")
                or f"https://music.apple.com/{country}/artist/{parsed.id}"
            )
            name = artist.get("artistName") or ""
            return MusicEntity(
                kind="artist",
                source="apple_music",
                source_url=link,
                title=name,
                artists=[name] if name else [],
                year=min(years) if years else None,
                cover_url=_apple_cover(
                    albums[0].get("artworkUrl100") if albums else None
                ),
                links={"apple_music": link},
                confidence={"apple_music": "exact"},
            )

        data = await self._itunes(
            "/lookup", {"id": parsed.id, "country": country}
        )
        results = (data or {}).get("results", [])
        if not results:
            return None
        item = results[0]

        if parsed.kind == "album":
            link = _clean_apple_url(
                item.get("collectionViewUrl")
                or f"https://music.apple.com/{country}/album/{parsed.id}"
            )
            return MusicEntity(
                kind="album",
                source="apple_music",
                source_url=link,
                title=item.get("collectionName") or "",
                artists=_split_artists(item.get("artistName") or ""),
                year=_year(item.get("releaseDate")),
                cover_url=_apple_cover(item.get("artworkUrl100")),
                track_count=item.get("trackCount"),
                links={"apple_music": link},
                confidence={"apple_music": "exact"},
            )

        if parsed.kind == "track":
            link = _clean_apple_url(
                item.get("trackViewUrl")
                or f"https://music.apple.com/{country}/song/{parsed.id}"
            )
            return MusicEntity(
                kind="track",
                source="apple_music",
                source_url=link,
                title=item.get("trackName") or "",
                artists=_split_artists(item.get("artistName") or ""),
                year=_year(item.get("releaseDate")),
                cover_url=_apple_cover(item.get("artworkUrl100")),
                duration_ms=item.get("trackTimeMillis"),
                links={"apple_music": link},
                confidence={"apple_music": "exact"},
            )

        return None

    async def _yt_json(self, key: str, ttl: float, fn):
        cached = self.cache.get_api(key)
        if cached is not None:
            return cached
        try:
            result = await asyncio.to_thread(fn)
        except Exception:
            log.exception("ytmusicapi call failed: %s", key)
            return None
        if result is not None:
            try:
                self.cache.set_api(key, result, ttl)
            except (TypeError, ValueError):
                log.debug("ytmusicapi result not cacheable: %s", key)
        return result

    async def _fetch_youtube(self, parsed: ParsedLink) -> MusicEntity | None:
        yt = self._get_yt()
        if yt is None:
            return None

        kind, ident = parsed.kind, parsed.id

        if kind == "album":
            playlist = await self._yt_json(
                f"yt_playlist:{ident}",
                LOOKUP_TTL,
                lambda: yt.get_playlist(ident, limit=1),
            )
            tracks = (playlist or {}).get("tracks") or []
            album_id = (
                (tracks[0].get("album") or {}).get("id")
                if tracks
                else None
            )
            if not album_id or not str(album_id).startswith("MPRE"):
                return None
            album = await self._yt_json(
                f"yt_album:{album_id}",
                LOOKUP_TTL,
                lambda: yt.get_album(album_id),
            )
            if not album:
                return None
            playlist_id = album.get("audioPlaylistId") or ident
            url = f"https://music.youtube.com/playlist?list={playlist_id}"
            return MusicEntity(
                kind="album",
                source="youtube",
                source_url=url,
                title=album.get("title") or "",
                artists=[
                    a["name"]
                    for a in album.get("artists", [])
                    if a.get("name")
                ],
                year=_year(album.get("year")),
                cover_url=_pick_thumb(album.get("thumbnails")),
                track_count=album.get("trackCount")
                or len(album.get("tracks") or [])
                or None,
                links={"youtube": url},
                confidence={"youtube": "exact"},
            )

        if kind == "track":
            watch = await self._yt_json(
                f"yt_watch:{ident}",
                LOOKUP_TTL,
                lambda: yt.get_watch_playlist(ident, limit=1),
            )
            tracks = (watch or {}).get("tracks") or []
            track = tracks[0] if tracks else None
            if not track:
                return None
            url = f"https://music.youtube.com/watch?v={ident}"
            return MusicEntity(
                kind="track",
                source="youtube",
                source_url=url,
                title=track.get("title") or "",
                artists=[
                    a["name"]
                    for a in track.get("artists", [])
                    if a.get("name")
                ],
                year=_year(track.get("year")),
                cover_url=_pick_thumb(
                    track.get("thumbnail") or track.get("thumbnails")
                ),
                duration_ms=_parse_duration(track.get("duration")),
                links={"youtube": url},
                confidence={"youtube": "exact"},
            )

        if kind == "artist":
            artist = await self._yt_json(
                f"yt_artist:{ident}",
                LOOKUP_TTL,
                lambda: yt.get_artist(ident),
            )
            if not artist or not artist.get("name"):
                return None
            url = f"https://music.youtube.com/channel/{ident}"
            name = artist.get("name") or ""
            return MusicEntity(
                kind="artist",
                source="youtube",
                source_url=url,
                title=name,
                artists=[name],
                cover_url=_pick_thumb(artist.get("thumbnails")),
                links={"youtube": url},
                confidence={"youtube": "exact"},
            )

        return None

    @staticmethod
    def _queries(entity: MusicEntity) -> list[str]:
        if entity.kind == "artist":
            return [entity.title]
        primary = entity.artists[0] if entity.artists else ""
        base = _norm_base(entity.title)
        raw_queries = []
        if primary:
            raw_queries.append(f"{entity.title} {primary}")
        raw_queries.append(entity.title)
        if base and base != _norm_full(entity.title):
            if primary:
                raw_queries.append(f"{base} {primary}")
            raw_queries.append(base)
        seen = []
        for q in raw_queries:
            q = " ".join(q.split())
            if q and q not in seen:
                seen.append(q)
        return seen

    async def _search_platform(self, platform: str, entity: MusicEntity):
        if platform == "spotify":
            await self._search_spotify(entity)
        elif platform == "apple_music":
            await self._search_apple(entity)
        elif platform == "youtube":
            await self._search_youtube(entity)

    def _choose(
        self,
        entity: MusicEntity,
        candidates: list[dict[str, Any]],
        require_url: bool = True,
    ) -> dict[str, Any] | None:
        best = None
        for cand in candidates:
            if not cand:
                continue
            if require_url and not cand.get("url"):
                continue
            score, confidence = match_candidate(entity, cand)
            if score <= 0:
                continue
            if best is None or score > best["score"]:
                best = {**cand, "score": score, "confidence": confidence}
        return best

    def _apply_best(
        self,
        entity: MusicEntity,
        platform: str,
        best: dict[str, Any],
        url: str,
    ):
        entity.links[platform] = url
        entity.confidence[platform] = best["confidence"]
        if entity.year is None and best.get("year"):
            entity.year = best["year"]
        if not entity.cover_url and best.get("cover"):
            entity.cover_url = best["cover"]

    async def _search_spotify(self, entity: MusicEntity):
        await self._search_spotify_scraper(entity)

    async def _search_spotify_scraper(self, entity: MusicEntity):
        client = self._get_scraper()
        if client is None:
            return

        kind = entity.kind
        for query in self._queries(entity):
            cache_key = f"scraper_search:{kind}:{query}"
            candidates = self.cache.get_api(cache_key)
            if candidates is None:
                candidates = await self._scraper_candidates(
                    client, entity, query
                )
                if candidates:
                    self.cache.set_api(
                        cache_key, candidates, SEARCH_TTL
                    )
            if not candidates:
                continue
            best = self._choose(entity, candidates)
            if best:
                self._apply_best(entity, "spotify", best, best["url"])
                return

    async def _scraper_candidates(
        self, client, entity: MusicEntity, query: str
    ) -> list[dict[str, Any]]:
        kind = entity.kind
        search_types = {
            "album": ("album",),
            "track": ("track",),
            "artist": ("artist",),
        }[kind]
        try:
            async with self._scraper_lock:
                results = await asyncio.to_thread(
                    lambda: client.search(
                        query, types=search_types, limit=6
                    )
                )
        except Exception:
            log.warning("SpotifyScraper search failed for %r.", query)
            return []

        candidates: list[dict[str, Any]] = []

        if kind == "track":
            for track in getattr(results, "tracks", []) or []:
                images = [
                    {"url": im.url, "width": im.width}
                    for im in (track.images or [])
                ]
                if not images and track.album is not None:
                    images = [
                        {"url": im.url, "width": im.width}
                        for im in (track.album.images or [])
                    ]
                release = track.release_date
                candidates.append(
                    {
                        "title": track.name or "",
                        "artists": [
                            a.name
                            for a in (track.artists or [])
                            if a.name
                        ],
                        "year": release.year if release else None,
                        "duration_ms": track.duration_ms,
                        "cover": _pick_thumb(images),
                        "url": track.url
                        or f"https://open.spotify.com/track/{track.id}",
                    }
                )
            return candidates

        if kind == "artist":
            for artist in getattr(results, "artists", []) or []:
                if not artist.name:
                    continue
                images = [
                    {"url": im.url, "width": im.width}
                    for im in (artist.images or [])
                ]
                candidates.append(
                    {
                        "title": artist.name,
                        "artists": [],
                        "cover": _pick_thumb(images),
                        "url": artist.url
                        or f"https://open.spotify.com/artist/{artist.id}",
                    }
                )
            return candidates

        refs = []
        for ref in getattr(results, "albums", []) or []:
            if not ref.name:
                continue
            title_score, _ = _title_score(entity.title, ref.name)
            if title_score >= 0.75:
                refs.append((title_score, ref))
        refs.sort(key=lambda pair: pair[0], reverse=True)

        for _, ref in refs[:2]:
            try:
                async with self._scraper_lock:
                    album = await asyncio.to_thread(
                        lambda rid=ref.id: client.get_album(rid)
                    )
            except Exception:
                log.debug(
                    "SpotifyScraper get_album failed for %s", ref.id
                )
                continue
            images = [
                {"url": im.url, "width": im.width}
                for im in (album.images or [])
            ]
            release = album.release_date
            candidates.append(
                {
                    "title": album.name or "",
                    "artists": [
                        a.name for a in (album.artists or []) if a.name
                    ],
                    "year": release.year if release else None,
                    "track_count": album.total_tracks,
                    "cover": _pick_thumb(images),
                    "url": album.url
                    or f"https://open.spotify.com/album/{album.id}",
                }
            )
        return candidates

    def _apple_candidate(
        self, item: dict[str, Any], kind: str
    ) -> dict[str, Any] | None:
        if kind == "album":
            url = item.get("collectionViewUrl")
            if not url:
                return None
            return {
                "title": item.get("collectionName") or "",
                "artists": _split_artists(item.get("artistName") or ""),
                "year": _year(item.get("releaseDate")),
                "track_count": item.get("trackCount"),
                "cover": _apple_cover(item.get("artworkUrl100")),
                "url": _clean_apple_url(url),
            }
        if kind == "track":
            url = item.get("trackViewUrl")
            if not url:
                return None
            return {
                "title": item.get("trackName") or "",
                "artists": _split_artists(item.get("artistName") or ""),
                "year": _year(item.get("releaseDate")),
                "duration_ms": item.get("trackTimeMillis"),
                "cover": _apple_cover(item.get("artworkUrl100")),
                "url": _clean_apple_url(url),
            }
        if kind == "artist":
            url = item.get("artistLinkUrl")
            if not url:
                return None
            return {
                "title": item.get("artistName") or "",
                "artists": [],
                "url": _clean_apple_url(url),
            }
        return None

    async def _search_apple(self, entity: MusicEntity):
        entity_type = {
            "album": "album",
            "track": "song",
            "artist": "musicArtist",
        }[entity.kind]

        for query in self._queries(entity):
            data = await self._itunes(
                "/search",
                {
                    "term": query,
                    "entity": entity_type,
                    "limit": 8,
                    "country": "US",
                },
            )
            results = (data or {}).get("results", [])
            candidates = [
                self._apple_candidate(item, entity.kind) for item in results
            ]
            best = self._choose(entity, [c for c in candidates if c])
            if best:
                self._apply_best(
                    entity, "apple_music", best, best["url"]
                )
                return

        for query in self._queries(entity):
            web_items = await self._apple_web_search(query, entity.kind)
            if not web_items:
                continue

            shortlist = []
            for item in web_items:
                score, _ = match_candidate(entity, item)
                if score > 0:
                    shortlist.append((score, item))
            shortlist.sort(key=lambda pair: pair[0], reverse=True)

            for _, item in shortlist[:2]:
                candidate = item
                if entity.kind != "artist":
                    candidate = await self._apple_enrich(
                        item, entity.kind
                    )
                best = self._choose(entity, [candidate])
                if best:
                    self._apply_best(
                        entity, "apple_music", best, best["url"]
                    )
                    return

    async def _apple_web_search(
        self, term: str, kind: str
    ) -> list[dict[str, Any]]:
        descriptor_kind = {
            "album": "album",
            "track": "song",
            "artist": "artist",
        }[kind]
        cache_key = f"apple_web:{kind}:{term}"
        cached = self.cache.get_api(cache_key)
        if cached is not None:
            return cached

        session = self._get_session()
        try:
            async with session.get(
                "https://music.apple.com/us/search",
                params={"term": term},
            ) as response:
                if response.status != 200:
                    return []
                html = await response.text()
        except Exception:
            log.debug("Apple Music web search failed for %r", term)
            return []

        match = re.search(
            r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>',
            html,
            re.S,
        )
        if not match:
            return []
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            return []

        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in data.get("data") or []:
            page_data = (page or {}).get("data") or {}
            for section in page_data.get("sections") or []:
                for item in section.get("items") or []:
                    descriptor = item.get("contentDescriptor") or {}
                    if descriptor.get("kind") != descriptor_kind:
                        continue
                    title = item.get("title")
                    ident = (descriptor.get("identifiers") or {}).get(
                        "storeAdamID"
                    )
                    if not title or not ident or ident in seen:
                        continue
                    seen.add(ident)

                    subtitle = item.get("subtitle") or ""
                    artists: list[str] = []
                    if "·" in subtitle:
                        artists = _split_artists(
                            subtitle.split("·", 1)[1].strip()
                        )
                    url = descriptor.get("url") or (
                        "https://music.apple.com/us/"
                        + {
                            "album": f"album/{ident}",
                            "track": f"song/{ident}",
                            "artist": f"artist/{ident}",
                        }[kind]
                    )
                    found.append(
                        {
                            "id": ident,
                            "title": title,
                            "artists": artists,
                            "url": _clean_apple_url(url),
                        }
                    )
        if found:
            self.cache.set_api(cache_key, found, SEARCH_TTL)
        return found

    async def _apple_enrich(
        self, item: dict[str, Any], kind: str
    ) -> dict[str, Any]:
        data = await self._itunes(
            "/lookup", {"id": item["id"], "country": "US"}
        )
        results = (data or {}).get("results", [])
        if results:
            candidate = self._apple_candidate(results[0], kind)
            if candidate:
                return candidate
        return item

    async def _search_youtube(self, entity: MusicEntity):
        yt = self._get_yt()
        if yt is None:
            return

        if entity.kind == "album":
            results = []
            for query in self._queries(entity):
                results = (
                    await self._yt_json(
                        f"yt_search:albums:{query}",
                        SEARCH_TTL,
                        lambda q=query: yt.search(
                            q, filter="albums", limit=5
                        ),
                    )
                    or []
                )
                if results:
                    break
            candidates = []
            for item in results:
                browse_id = item.get("browseId")
                if not browse_id:
                    continue
                candidates.append(
                    {
                        "title": item.get("title") or "",
                        "artists": [
                            a["name"]
                            for a in item.get("artists", [])
                            if a.get("name")
                        ],
                        "year": _year(item.get("year")),
                        "browse_id": browse_id,
                    }
                )
            best = self._choose(entity, candidates, require_url=False)
            if not best:
                return

            album = await self._yt_json(
                f"yt_album:{best['browse_id']}",
                LOOKUP_TTL,
                lambda: yt.get_album(best["browse_id"]),
            )
            if not album:
                return
            playlist_id = album.get("audioPlaylistId")
            if not playlist_id:
                return

            full = {
                "title": album.get("title") or best["title"],
                "artists": [
                    a["name"]
                    for a in album.get("artists", [])
                    if a.get("name")
                ],
                "year": _year(album.get("year")),
                "track_count": album.get("trackCount")
                or len(album.get("tracks") or [])
                or None,
                "cover": _pick_thumb(album.get("thumbnails")),
                "url": f"https://music.youtube.com/playlist?list={playlist_id}",
            }
            best_full = self._choose(entity, [full])
            if best_full:
                self._apply_best(
                    entity, "youtube", best_full, full["url"]
                )
            return

        if entity.kind == "track":
            results = []
            for query in self._queries(entity):
                results = (
                    await self._yt_json(
                        f"yt_search:songs:{query}",
                        SEARCH_TTL,
                        lambda q=query: yt.search(
                            q, filter="songs", limit=5
                        ),
                    )
                    or []
                )
                if results:
                    break
            candidates = []
            for item in results:
                video_id = item.get("videoId")
                if not video_id:
                    continue
                candidates.append(
                    {
                        "title": item.get("title") or "",
                        "artists": [
                            a["name"]
                            for a in item.get("artists", [])
                            if a.get("name")
                        ],
                        "year": _year(item.get("year")),
                        "duration_ms": _parse_duration(
                            item.get("duration")
                        ),
                        "cover": _pick_thumb(item.get("thumbnails")),
                        "url": f"https://music.youtube.com/watch?v={video_id}",
                    }
                )
            best = self._choose(entity, candidates)
            if best:
                self._apply_best(
                    entity, "youtube", best, best["url"]
                )
            return

        if entity.kind == "artist":
            results = (
                await self._yt_json(
                    f"yt_search:artists:{entity.title}",
                    SEARCH_TTL,
                    lambda: yt.search(
                        entity.title, filter="artists", limit=5
                    ),
                )
                or []
            )
            candidates = []
            for item in results:
                browse_id = item.get("browseId")
                name = item.get("artist")
                if not browse_id or not name:
                    continue
                candidates.append(
                    {
                        "title": name,
                        "artists": [],
                        "cover": _pick_thumb(item.get("thumbnails")),
                        "url": (
                            "https://music.youtube.com/channel/"
                            f"{browse_id}"
                        ),
                    }
                )
            best = self._choose(entity, candidates)
            if best:
                self._apply_best(
                    entity, "youtube", best, best["url"]
                )

_default_resolver: MusicLinkResolver | None = None

def get_resolver() -> MusicLinkResolver:
    global _default_resolver
    if _default_resolver is None:
        _default_resolver = MusicLinkResolver()
    return _default_resolver
