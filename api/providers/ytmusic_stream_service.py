"""YouTube Music audio streaming via yt-dlp.

Searches YouTube Music for a track by artist + title, extracts the direct
audio stream URL (without downloading) and proxies the audio bytes back to
the browser.

``title`` / ``artist`` on the returned :class:`StreamInfo` are always the
metadata the caller passed in.  YouTube's own title/uploader are kept in
``source_title`` / ``source_artist`` for logging and debugging only.

Extracted URLs are cached for ``_URL_TTL_SECONDS`` (YouTube playback URLs
usually expire after ~4-6 hours).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import AsyncIterator, Callable, TypeVar

import httpx
from yt_dlp import YoutubeDL
from ytmusicapi import YTMusic

import db
from config import settings
from providers import PlaybackRecording

logger = logging.getLogger(__name__)

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_CACHE_MAX_ENTRIES = 200
_URL_TTL_SECONDS = 2 * 3600
_EXTRACT_TIMEOUT_SECONDS = 45
_PROXY_CHUNK_SIZE = 128 * 1024  # 128 KiB
# googlevideo throttles one request for a whole file to about playback speed (31 KB/s
# measured on the server) but serves bounded byte ranges at full speed (~4.8 MB/s), so
# the proxy fetches upstream in ranges of at most this size, like YouTube's own clients
# and yt-dlp's downloader. The client still sees one response.
_UPSTREAM_RANGE_BYTES = 10 * 1024 * 1024
_RANGE_REQUEST = re.compile(r"^bytes=(\d+)-(\d*)$")
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")

_UPSTREAM_RETRY_STATUSES = frozenset({401, 403, 410, 429, 500, 502, 503, 504})
_STREAM_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Content-Range",
    "Accept-Ranges",
)
_HEAD_RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Accept-Ranges")

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

_MV_WORDS = r"(official\s+)?(music\s+video|video|mv|m/v|visualizer|audio\s+video)"
_MV_REGEX = re.compile(
    rf"\b{_MV_WORDS}\b|[\[\(]\s*(official\s+)?(mv|m/v|music\s+video|video|visualizer)\s*[\]\)]",
    re.IGNORECASE,
)
_MV_WORDS_REGEX = re.compile(rf"\b{_MV_WORDS}\b", re.IGNORECASE)
# A karaoke "video" is wanted for being instrumental: never swap it for the studio audio.
_KARAOKE_REGEX = re.compile(r"karaoke|instrumental|off[\s-]*vocal|\bbeat\b|\bktv\b", re.IGNORECASE)
_BRACKETS_REGEX = re.compile(r"[\(\[].*?[\)\]]")
_WHITESPACE_REGEX = re.compile(r"\s+")

# A studio/art track: YouTube Music's own audio upload, never a music video.
_STUDIO_VIDEO_TYPE = "MUSIC_VIDEO_TYPE_ATV"
# Candidate selection tolerates remasters and radio edits; a track that differs
# by more than this is a different recording (live, extended, a full album).
_DURATION_TOLERANCE_S = 30.0
_DURATION_TOLERANCE_RATIO = 0.25
# After extraction: a result this far off the expected length is the wrong
# video (e.g. a 92-minute M/V matched for a 3-minute song).
_GROSS_DURATION_TOLERANCE_S = 60.0
_GROSS_DURATION_TOLERANCE_RATIO = 0.5

_YDL_BASE_OPTIONS: dict[str, object] = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    # The production image already includes Node for YouTube's JS challenges.
    "js_runtimes": {"node": {}},
}
if settings.outbound_proxy:
    _YDL_BASE_OPTIONS["proxy"] = settings.outbound_proxy
_YT_COOKIES_FILE = settings.music_db_path.parent / "yt_cookies.txt"
if _YT_COOKIES_FILE.is_file():
    _YDL_BASE_OPTIONS["cookiefile"] = str(_YT_COOKIES_FILE)
_YDL_FLAT_OPTIONS: dict[str, object] = {**_YDL_BASE_OPTIONS, "extract_flat": True}
_YDL_OPUS_OPTIONS: dict[str, object] = {
    **_YDL_BASE_OPTIONS,
    "extract_flat": False,
    "skip_download": True,
    "format": "bestaudio[acodec^=opus]/bestaudio[ext=webm][acodec^=opus]",
    "format_sort": ["abr", "acodec:opus", "ext"],
}
# Callers ask for m4a because they advertise audio/mp4 (Subsonic song Child) or
# play on AVPlayer, which cannot decode WebM/Opus. Sorting by abr first let the
# higher-bitrate Opus stream win, so filter to AAC/M4A before ranking by bitrate.
# Do not fall back to ``bestaudio`` here: that can silently return WebM/Opus
# and breaks iOS AVPlayer even though the caller requested M4A.
_YDL_M4A_OPTIONS: dict[str, object] = {
    **_YDL_BASE_OPTIONS,
    "extract_flat": False,
    "skip_download": True,
    "format": "bestaudio[ext=m4a][acodec^=mp4a]/bestaudio[ext=m4a]",
    "format_sort": ["abr", "acodec:mp4a", "ext"],
}


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StreamInfo:
    """Resolved metadata + audio URL for one YouTube Music track."""

    video_id: str
    title: str  # caller-supplied (falls back to YouTube's title)
    artist: str  # caller-supplied (falls back to YouTube's uploader)
    duration_s: float | None
    thumbnail: str | None
    audio_url: str
    content_type: str
    http_headers: dict[str, str] = field(default_factory=dict)
    source_title: str = ""  # what YouTube calls the video
    source_artist: str = ""  # YouTube uploader / channel
    size_bytes: int | None = None
    source_video_id: str = ""  # Preserved when video_id becomes a request/cache alias.

    def with_metadata(self, title: str | None, artist: str | None) -> StreamInfo:
        """Return a copy whose title/artist are overridden when given."""
        title = (title or "").strip()
        artist = (artist or "").strip()
        if not title and not artist:
            return self
        return replace(self, title=title or self.title, artist=artist or self.artist)


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class _StreamCache:
    """LRU + TTL cache keyed by ``video_id`` with a secondary search-key index."""

    def __init__(self, max_entries: int, ttl_seconds: float) -> None:
        self._max = max_entries
        self._ttl = ttl_seconds
        self._entries: OrderedDict[str, tuple[StreamInfo, float]] = OrderedDict()
        self._search_to_vid: dict[str, str] = {}
        self._vid_to_searches: dict[str, set[str]] = {}

    @staticmethod
    def search_key(artist: str, track: str) -> str:
        return f"{artist.lower().strip()}|{track.lower().strip()}"

    def get_by_video_id(self, video_id: str) -> StreamInfo | None:
        item = self._entries.get(video_id)
        if item is None:
            return None
        info, created_at = item
        if time.monotonic() - created_at >= self._ttl:
            self.evict(video_id)
            return None
        self._entries.move_to_end(video_id)
        return info

    def get_by_search(self, key: str) -> StreamInfo | None:
        video_id = self._search_to_vid.get(key)
        return self.get_by_video_id(video_id) if video_id else None

    def put(self, info: StreamInfo, search_key: str | None = None) -> None:
        self._entries[info.video_id] = (info, time.monotonic())
        self._entries.move_to_end(info.video_id)
        if search_key:
            self._search_to_vid[search_key] = info.video_id
            self._vid_to_searches.setdefault(info.video_id, set()).add(search_key)
        while len(self._entries) > self._max:
            oldest, _ = self._entries.popitem(last=False)
            self._drop_search_keys(oldest)

    def evict(self, video_id: str) -> None:
        self._entries.pop(video_id, None)
        self._drop_search_keys(video_id)

    def _drop_search_keys(self, video_id: str) -> None:
        for key in self._vid_to_searches.pop(video_id, ()):
            self._search_to_vid.pop(key, None)


# ---------------------------------------------------------------------------
# yt-dlp backend (blocking; always run in a worker thread)
# ---------------------------------------------------------------------------


_BOT_CHECK_FALLBACK_CLIENTS: tuple[list[str], ...] = (["android_vr"], ["tv"], ["ios"])
# Audio streams also retry browsers' player clients, not just the bot-check ones.
_FALLBACK_CLIENTS: tuple[list[str], ...] = (
    *_BOT_CHECK_FALLBACK_CLIENTS, ["web_safari"], ["mweb"]
)


def _is_bot_check(exc: Exception) -> bool:
    return "not a bot" in str(exc).lower()


class _YtDlp:
    """Thin, synchronous wrapper around yt-dlp."""

    @staticmethod
    def _to_stream_info(
        info: dict, video_id: str, *, expected_format: str = "opus"
    ) -> StreamInfo | None:
        audio_url = info.get("url")
        if not audio_url:
            return None
        if expected_format == "m4a":
            # Keep the contract defensive in case yt-dlp changes selector
            # behaviour or a provider returns an unexpected format.
            extension = str(info.get("ext") or info.get("audio_ext") or "").lower()
            codec = str(info.get("acodec") or "").lower()
            if extension != "m4a" or not codec.startswith("mp4a"):
                return None
        elif expected_format == "opus":
            codec = str(info.get("acodec") or "").lower()
            if not codec.startswith("opus"):
                return None
        source_title = str(info.get("title") or "Unknown")
        source_artist = str(info.get("uploader") or info.get("channel") or "Unknown")
        try:
            size_bytes = int(info.get("filesize") or info.get("filesize_approx") or 0) or None
        except (TypeError, ValueError):
            size_bytes = None
        return StreamInfo(
            video_id=video_id,
            source_video_id=str(info.get("id") or video_id),
            title=source_title,
            artist=source_artist,
            duration_s=info.get("duration"),
            thumbnail=str(info.get("thumbnail") or "") or None,
            audio_url=str(audio_url),
            content_type=str(info.get("audio_ext") or "webm"),
            http_headers=dict(info.get("http_headers") or {}),
            source_title=source_title,
            source_artist=source_artist,
            size_bytes=size_bytes,
        )

    @staticmethod
    def extract_video(video_id: str, fmt: str = "opus") -> StreamInfo | None:
        """Extract the audio URL for a known YouTube Music video."""
        url = f"https://www.youtube.com/watch?v={video_id}"
        options = _YDL_M4A_OPTIONS if fmt == "m4a" else _YDL_OPUS_OPTIONS
        info = None
        for attempt in range(2):
            try:
                with YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
                break
            except Exception as exc:
                if attempt == 0 and ("SSLError" in str(exc) or "UNEXPECTED_EOF" in str(exc)):
                    continue
                last_exc = exc
                # A bot check is an IP/session-level block: every player client fails
                # the same way. Rotating them just multiplies the wait by five, so
                # fail immediately and let the caller ask for YouTube cookies.
                if _is_bot_check(exc):
                    raise
                # Timeouts and client-specific extractor errors can recover with
                # another YouTube player client.
                for client in _FALLBACK_CLIENTS:
                    fallback_opts = {
                        **options,
                        "extractor_args": {"youtube": {"player_client": client}},
                    }
                    if fmt == "m4a":
                        fallback_opts["format"] = (
                            "bestaudio[ext=m4a][acodec^=mp4a]/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]"
                        )
                    try:
                        with YoutubeDL(fallback_opts) as ydl:
                            info = ydl.extract_info(url, download=False)
                        logger.info(
                            "yt-dlp fallback %s succeeded for %s after %s",
                            client,
                            video_id,
                            type(exc).__name__,
                        )
                        break
                    except Exception as fb_exc:  # noqa: BLE001
                        last_exc = fb_exc
                else:
                    raise last_exc from exc
                break
        return (
            _YtDlp._to_stream_info(info, video_id, expected_format=fmt)
            if isinstance(info, dict)
            else None
        )

    @staticmethod
    def _music_search_candidates(query: str) -> list[tuple[str, str]]:
        """Flat-search YouTube Music, return ``(video_id, title)`` candidates."""
        search_url = f"https://music.youtube.com/search?q={urllib.parse.quote(query)}"
        with YoutubeDL(_YDL_FLAT_OPTIONS) as ydl:
            try:
                info = ydl.extract_info(search_url, download=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("YouTube Music flat search failed for %r: %s", query, exc)
                return []

        entries = info.get("entries") if isinstance(info, dict) else None
        candidates: list[tuple[str, str]] = []
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            vid = entry.get("id")
            # Watch entries have 11-char IDs; skip browse/channel/playlist IDs.
            if isinstance(vid, str) and len(vid) == 11 and not vid.startswith(("UC", "VL", "MP")):
                candidates.append((vid, entry.get("title") or ""))
        return candidates

    @staticmethod
    def search_videos(query: str, limit: int = 10) -> list[dict]:
        """Flat YouTube search (not YouTube Music, which carries few karaoke
        uploads): ``id``, ``title``, ``duration``, ``channel`` per video."""
        with YoutubeDL(_YDL_FLAT_OPTIONS) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        results: list[dict] = []
        for entry in (info.get("entries") if isinstance(info, dict) else None) or []:
            if not isinstance(entry, dict):
                continue
            vid = entry.get("id")
            if isinstance(vid, str) and len(vid) == 11:
                results.append(
                    {
                        "id": vid,
                        "title": str(entry.get("title") or ""),
                        "duration": entry.get("duration"),
                        "channel": str(entry.get("channel") or entry.get("uploader") or ""),
                        "thumbnails": entry.get("thumbnails") or [],
                    }
                )
        return results

    @staticmethod
    def search(query: str, fmt: str = "opus") -> StreamInfo | None:
        """Find the best audio match for *query*.

        1. YouTube Music search, preferring titles without music-video keywords
           (studio audio, no video intros).
        2. Fallback: plain ``ytsearch1`` with an "audio" hint.
        """
        candidates = _YtDlp._music_search_candidates(query)
        if candidates:
            preferred = next((vid for vid, title in candidates if not _MV_REGEX.search(title)), None)
            video_id = preferred or candidates[0][0]
            result = _YtDlp.extract_video(video_id, fmt)
            if result is not None:
                return result

        fallback_query = f"{query} audio"
        options = {**(_YDL_M4A_OPTIONS if fmt == "m4a" else _YDL_OPUS_OPTIONS), "default_search": "ytsearch1"}
        with YoutubeDL(options) as ydl:
            try:
                info = ydl.extract_info(fallback_query, download=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("YouTube fallback search failed for %r: %s", fallback_query, exc)
                return None

        if not isinstance(info, dict):
            return None
        entries = info.get("entries")
        if isinstance(entries, list) and entries:
            info = entries[0]
        if not isinstance(info, dict) or not info.get("id"):
            return None
        return _YtDlp._to_stream_info(
            info, str(info["id"]), expected_format=fmt
        )


def _clean_mv_title(title: str) -> str:
    """Strip '(Official MV)', 'Music Video', ... from a YouTube title."""
    cleaned = _BRACKETS_REGEX.sub("", title)
    cleaned = _MV_WORDS_REGEX.sub("", cleaned)
    return _WHITESPACE_REGEX.sub(" ", cleaned).strip()


def _duration_matches(value: object, expected: float | None) -> bool:
    """True when *value* is close to *expected* seconds, or either is unknown."""
    if not expected or not isinstance(value, (int, float)) or value <= 0:
        return True
    return abs(float(value) - expected) <= max(
        _DURATION_TOLERANCE_S, expected * _DURATION_TOLERANCE_RATIO
    )


def _duration_grossly_wrong(value: float | None, expected: float | None) -> bool:
    """True when *value* cannot be the same recording as *expected*."""
    if not expected or not value or value <= 0:
        return False
    return abs(value - expected) > max(
        _GROSS_DURATION_TOLERANCE_S, expected * _GROSS_DURATION_TOLERANCE_RATIO
    )


def _rank_track_ids(tracks: list[dict], expected_duration_s: float | None) -> list[str]:
    """Video ids of YouTube Music search *tracks*, best match first.

    Studio tracks rank above uploads and music videos, then length decides:
    a candidate whose duration is far from *expected_duration_s* is skipped
    when a closer one exists.
    """
    seen: set[str] = set()
    ranked: list[tuple[int, dict]] = []
    for track in tracks:
        if not isinstance(track, dict):
            continue
        video_id = track.get("videoId")
        if not isinstance(video_id, str) or len(video_id) != 11 or video_id in seen:
            continue
        seen.add(video_id)
        if track.get("videoType") == _STUDIO_VIDEO_TYPE:
            rank = 0
        elif not _MV_REGEX.search(str(track.get("title") or "")):
            rank = 1
        else:
            rank = 2
        ranked.append((rank, track))

    ranked.sort(key=lambda item: item[0])
    ordered = [track for _, track in ranked]
    matching = [
        t for t in ordered if _duration_matches(t.get("duration_seconds"), expected_duration_s)
    ]
    return [str(t["videoId"]) for t in (matching or ordered)]


def _bare_video_id(cache_key: str) -> str:
    """The public id of a cache entry keyed ``<video_id>:<fmt>``."""
    return cache_key.rsplit(":", 1)[0]


# ---------------------------------------------------------------------------
# Learned durations
# ---------------------------------------------------------------------------

# Listing rows (radio, playlists, Spotify imports) often carry a stale or
# truncated length for a video; yt-dlp reports the real one on extraction.
# Remember it so the Subsonic child for a yt- track is served (and capped by
# clients) with the length of the bytes that will actually play.
_DURATION_CACHE_MAX = 4096
_known_durations: OrderedDict[str, float] = OrderedDict()


def remember_duration(video_id: str, duration_s: float | None) -> None:
    if not duration_s or duration_s <= 0:
        return
    _known_durations[video_id] = float(duration_s)
    _known_durations.move_to_end(video_id)
    while len(_known_durations) > _DURATION_CACHE_MAX:
        _known_durations.popitem(last=False)


def known_duration(video_id: str) -> float | None:
    """Length learned at extraction time, if this process has extracted the video."""
    return _known_durations.get(video_id)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class YTMusicStreamService:
    """Search YouTube Music and proxy audio streams."""

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._http = http_client
        self._cache = _StreamCache(_CACHE_MAX_ENTRIES, _URL_TTL_SECONDS)
        # Safari can issue several probes for the same media URL with
        # different Range headers. Share one yt-dlp extraction between them;
        # canceling one client request must not cancel the shared extraction.
        self._inflight_extractions: dict[str, asyncio.Task[StreamInfo]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def search(
        self,
        artist: str,
        track: str,
        fmt: str = "opus",
        expected_duration_s: float | None = None,
    ) -> StreamInfo:
        """Find *track* by *artist* on YouTube Music and return stream info.

        The returned ``title``/``artist`` are exactly *track*/*artist* as
        passed in (YouTube's values live in ``source_title``/``source_artist``).

        *expected_duration_s* (e.g. Spotify's track length) keeps a very
        different recording — a music video, an extended mix — from being
        chosen for the song.

        The result is cached under the key ``proxy_stream`` resolves with, so
        streaming the very next request costs no second extraction.

        Raises ``ValueError`` when no match is found.
        """
        base_key = _StreamCache.search_key(artist, track)
        key = f"{base_key}:{fmt}"
        cached = self._cache.get_by_search(key)
        if cached is not None:
            return replace(cached, video_id=_bare_video_id(cached.video_id))

        db_key = f"yt:{base_key}"
        db_cached = await db.get_stream_resolve(db_key)
        if db_cached and db_cached[0] == "youtube":
            try:
                info = await self._extract_by_video_id(db_cached[1], fmt)
                info = info.with_metadata(title=track, artist=artist)
                self._cache.put(replace(info, video_id=f"{info.video_id}:{fmt}"), search_key=key)
                return info
            except Exception as exc:  # noqa: BLE001 - fall back to fresh search
                logger.info("Cached video id %s failed for %r: %s", db_cached[1], base_key, exc)

        query = f"{artist} {track}".strip()
        # ytmusicapi answers in well under a second with ids *and* durations;
        # a yt-dlp search costs several seconds and yields no durations.
        candidates = await self._candidate_ids(query, expected_duration_s)
        if candidates:
            info = await self._extract_matching(candidates, fmt, expected_duration_s)
            if info is not None:
                info = info.with_metadata(title=track, artist=artist)
                self._cache.put(replace(info, video_id=f"{info.video_id}:{fmt}"), search_key=key)
                await db.save_stream_resolve(db_key, "youtube", info.video_id)
                return info

        result = await self._run_blocking(_YtDlp.search, query, fmt, what="search")
        if result is None:
            label = f"'{artist} - {track}'" if artist else f"'{track}'"
            raise ValueError(f"No result found for {label}")

        info = result.with_metadata(title=track, artist=artist)
        remember_duration(info.video_id, info.duration_s)
        self._cache.put(replace(info, video_id=f"{info.video_id}:{fmt}"), search_key=key)
        await db.save_stream_resolve(db_key, "youtube", info.video_id)
        return info

    async def _candidate_ids(self, query: str, expected_duration_s: float | None) -> list[str]:
        """Video ids for *query*, best match first; empty when the fast search fails."""
        try:
            tracks = await self.search_tracks(query, limit=10)
        except Exception as exc:  # noqa: BLE001 - the yt-dlp search path still runs
            logger.warning("YouTube Music search failed for %r: %s", query, exc)
            return []
        return _rank_track_ids(tracks, expected_duration_s)

    async def _extract_matching(
        self, video_ids: list[str], fmt: str, expected_duration_s: float | None
    ) -> StreamInfo | None:
        """Extract the first candidate whose own length fits; the closest when none fits."""
        fallback: StreamInfo | None = None
        for video_id in video_ids[:2]:
            try:
                info = await self._extract_by_video_id(video_id, fmt)
            except Exception as exc:  # noqa: BLE001 - try the next candidate
                logger.info("Extraction failed for candidate %s: %s", video_id, exc)
                continue
            if not _duration_grossly_wrong(info.duration_s, expected_duration_s):
                return info
            logger.info(
                "Candidate %s is %ss, not the expected %ss; trying the next one",
                video_id, info.duration_s, expected_duration_s,
            )
            fallback = fallback or info
        return fallback

    async def _get_radio_for_video_cached(self, video_id: str, limit: int = 25) -> list[dict]:
        """Fetch Radio (mix) tracks for a video_id, using a short-lived in-memory cache."""
        if not hasattr(self, "_radio_cache"):
            self._radio_cache = OrderedDict()

        if video_id in self._radio_cache:
            entry, timestamp = self._radio_cache[video_id]
            if time.monotonic() - timestamp < 3600:
                self._radio_cache.move_to_end(video_id)
                return entry

        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            return yt.get_watch_playlist(videoId=video_id, radio=True, limit=limit)

        try:
            wl = await self._run_blocking(_fetch, what="smart discover radio")
            if not isinstance(wl, dict) or not wl.get("tracks"):
                return []

            tracks = wl["tracks"]
            self._radio_cache[video_id] = (tracks, time.monotonic())
            while len(self._radio_cache) > 100:
                self._radio_cache.popitem(last=False)

            return tracks
        except Exception as e:
            logger.warning("YTMusic radio failed for video_id %r: %s", video_id, e)
            return []

    async def get_smart_discover(self, video_ids: list[str], limit: int = 15) -> list[dict]:
        """Fetch Radio tracks for multiple seeds and interleave them for diversity."""
        from collections import Counter

        seen = set(video_ids)
        seeds = video_ids[-5:]
        if not seeds:
            return []

        # One seed (a station) has to fill the whole list from its own mix.
        per_seed = max(25, limit) if len(seeds) == 1 else 25
        results = await asyncio.gather(
            *(self._get_radio_for_video_cached(vid, limit=per_seed) for vid in seeds)
        )

        score: Counter = Counter()
        info: dict[str, dict] = {}
        per_seed_lists: list[list[str]] = []

        for tracks in results:
            seed_vids = []
            for t in tracks:
                vid = t.get("videoId")
                if not vid or vid in seen:
                    continue
                score[vid] += 1
                info[vid] = t
                seed_vids.append(vid)
            per_seed_lists.append(seed_vids)

        # Within each seed's list, put higher-overlap tracks first
        for seed_vids in per_seed_lists:
            seed_vids.sort(key=lambda v: score[v], reverse=True)

        # Round-robin across seeds so no single seed dominates the result
        merged: list[dict] = []
        used: set[str] = set()
        idx = 0
        while len(merged) < limit and any(idx < len(lst) for lst in per_seed_lists):
            for seed_vids in per_seed_lists:
                if idx < len(seed_vids):
                    vid = seed_vids[idx]
                    if vid not in used:
                        used.add(vid)
                        merged.append(info[vid])
                        if len(merged) >= limit:
                            break
            idx += 1

        return merged

    async def get_artist_top_songs(self, artist_name: str, limit: int = 50) -> list[dict]:
        """Fetch top songs for an artist from YouTube Music."""
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            res = yt.search(artist_name, filter="artists", limit=1)
            if not res:
                return []
            artist_info = yt.get_artist(res[0]["browseId"])
            songs = artist_info.get("songs")
            if not songs:
                return []
            if songs.get("browseId") and limit > len(songs.get("results", [])):
                try:
                    full = yt.get_playlist(songs["browseId"], limit=limit)
                    return full.get("tracks", songs.get("results", []))
                except Exception:
                    return songs.get("results", [])
            return songs.get("results", [])

        try:
            tracks = await self._run_blocking(_fetch, what="artist top songs")
            return tracks[:limit] if tracks else []
        except Exception as e:
            logger.warning("YTMusic top songs failed for %r: %s", artist_name, e)
            return []

    async def search_tracks(self, query: str, limit: int = 20) -> list[dict]:
        """Songs matching *query* on YouTube Music (raw ytmusicapi results)."""
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            return yt.search(query, filter="songs", limit=limit) or []

        results = await self._run_blocking(_fetch, what="track search")
        return [r for r in results if isinstance(r, dict) and r.get("videoId")][:limit]

    async def track_meta(self, video_id: str) -> dict | None:
        """Artist/title/duration for a video id, in the shape ``song_from_yt`` expects.

        Used before a FLAC lookup so a ``yt-`` queue item can still try the
        bridge even when the process no longer has the result that listed it.
        """
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            song = yt.get_song(video_id)
            if isinstance(song, dict) and isinstance(song.get("videoDetails"), dict):
                return song
            watch = yt.get_watch_playlist(videoId=video_id, limit=1)
            tracks = (watch or {}).get("tracks") if isinstance(watch, dict) else None
            if isinstance(tracks, list) and tracks and isinstance(tracks[0], dict):
                return {"_watch_track": tracks[0]}
            return song

        try:
            data = await self._run_blocking(_fetch, what="track metadata")
        except Exception as exc:  # noqa: BLE001 - metadata is best-effort
            logger.warning("YTMusic metadata failed for %s: %s", video_id, exc)
            return None
        if isinstance(data, dict) and isinstance(data.get("_watch_track"), dict):
            wt = data["_watch_track"]
            title = str(wt.get("title") or "").strip()
            if not title:
                return None
            duration = 0
            length = str(wt.get("length") or "")
            if length and all(part.isdigit() for part in length.split(":")):
                for part in length.split(":"):
                    duration = duration * 60 + int(part)
            return {
                "videoId": video_id,
                "title": title,
                "artists": wt.get("artists") or [],
                "duration_seconds": duration,
                "thumbnails": wt.get("thumbnail") or wt.get("thumbnails") or [],
            }
        details = (data or {}).get("videoDetails") if isinstance(data, dict) else None
        if not isinstance(details, dict):
            return None
        title = str(details.get("title") or "").strip()
        if not title:
            return None
        try:
            duration = int(details.get("lengthSeconds") or 0)
        except (TypeError, ValueError):
            duration = 0
        thumbnails = ((details.get("thumbnail") or {}).get("thumbnails")) or []
        return {
            "videoId": video_id,
            "title": title,
            "artists": [{"name": str(details.get("author") or "").strip()}],
            "duration_seconds": duration,
            "thumbnails": thumbnails,
        }

    async def get_chart_songs(self, country: str = "VN", limit: int = 20) -> list[dict]:
        """Tracks of the country's YouTube Music trending chart.

        Prefers the "Trending 20 <country>" playlist (only some regions have one),
        then the daily top music videos chart; unknown regions fall back to VN.
        """
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            charts = yt.get_charts(country) or {}
            playlists = charts.get("videos") or []
            if not playlists and country != "VN":
                playlists = (yt.get_charts("VN") or {}).get("videos") or []
            if not playlists:
                return []
            pick = next(
                (p for p in playlists if str(p.get("title", "")).lower().startswith("trending")),
                None,
            ) or next(
                (p for p in playlists if "daily" in str(p.get("title", "")).lower()),
                playlists[0],
            )
            return yt.get_playlist(pick["playlistId"], limit=limit).get("tracks") or []

        try:
            tracks = await self._run_blocking(_fetch, what="trending chart")
            return tracks[:limit] if tracks else []
        except Exception as e:
            logger.warning("YTMusic trending chart failed for %r: %s", country, e)
            return []

    async def get_new_releases(self, limit: int = 20) -> list[dict]:
        """Fetch YouTube Music's default latest album releases."""
        def _fetch():
            existing = getattr(self, "_yt_client", None)
            yt = existing or YTMusic()
            return (yt.get_explore() or {}).get("new_releases") or []

        try:
            releases = await self._run_blocking(_fetch, what="new releases")
            return releases[:limit] if releases else []
        except Exception as e:
            logger.warning("YTMusic new releases failed: %s", e)
            return []

    async def get_chart_playlists(self, country: str = "VN", limit: int = 10) -> list[dict]:
        """Playlists of the country's YouTube Music trending chart."""
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            def get_vids(c):
                ch = yt.get_charts(c) or {}
                return ch.get("videos") or []

            playlists = get_vids(country)
            if country != "ZZ":
                playlists.extend(get_vids("ZZ"))
            if country != "US":
                playlists.extend(get_vids("US"))
            if country != "VN":
                playlists.extend(get_vids("VN"))

            seen = set()
            result = []
            for p in playlists:
                pid = p.get("playlistId")
                if pid and pid not in seen:
                    seen.add(pid)
                    result.append(p)

            return result[:limit]

        try:
            return await self._run_blocking(_fetch, what="trending playlists")
        except Exception as e:
            logger.warning("YTMusic trending playlists failed for %r: %s", country, e)
            return []

    async def get_radio_playlists(self, limit: int = 15) -> list[dict]:
        """Fetch YouTube Music radio and mix playlists."""
        def _fetch():
            yt = getattr(self, "_yt_client", None) or YTMusic()
            # Searching for 'mix' or 'radio' returns YouTube Music's auto-generated mixes
            return yt.search("mix", filter="playlists", limit=limit) or []

        try:
            return await self._run_blocking(_fetch, what="radio playlists")
        except Exception as e:
            logger.warning("YTMusic radio playlists failed: %s", e)
            return []

    async def stream_info(self, video_id: str, fmt: str = "opus") -> StreamInfo:
        """Resolved audio URL (+ the headers it needs) for *video_id*, from the cache when warm."""
        return await self._resolve(video_id, None, None, fmt)

    async def search_videos(self, query: str, limit: int = 10) -> list[dict]:
        return await self._run_blocking(_YtDlp.search_videos, query, limit, what="search")

    async def video_meta(self, video_id: str) -> dict:
        info = await self._resolve(f"ytv-{video_id}", None, None, settings.yt_format)
        return {
            "videoId": video_id,
            "title": info.title,
            "artists": [{"name": info.artist}],
            "duration_seconds": info.duration_s,
            "thumbnails": [{"url": info.thumbnail}] if info.thumbnail else [],
        }

    def evict_by_video_id(self, video_id: str) -> None:
        """Drop every cached entry for *video_id*."""
        self._cache.evict(f"{video_id}:opus")
        self._cache.evict(f"{video_id}:m4a")

    async def proxy_stream(
        self,
        video_id: str,
        range_header: str | None = None,
        *,
        title: str | None = None,
        artist: str | None = None,
        fmt: str = "opus",
        recording: PlaybackRecording | None = None,
    ) -> tuple[AsyncIterator[bytes], dict[str, str], int]:
        """Proxy the audio bytes for *video_id*.

        Returns ``(chunks_iterator, response_headers, status_code)``; the
        caller wraps these in a ``StreamingResponse``.  Pass *title*/*artist*
        so the caller's metadata survives a cache miss (e.g. server restart).
        """
        info = await self._resolve(video_id, title, artist, fmt)
        requested = _parse_range(range_header)
        if range_header and requested is None:
            # Suffix or multi-part ranges: rare, so pass them through as they are.
            return await self._proxy_single(info, range_header, fmt, recording)

        start, end = requested or (0, None)
        first_end = start + _UPSTREAM_RANGE_BYTES - 1
        if end is not None:
            first_end = min(first_end, end)
        upstream = await self._open_upstream("GET", info, f"bytes={start}-{first_end}", fmt, recording)
        content_range = _CONTENT_RANGE.match(upstream.headers.get("Content-Range", ""))
        if upstream.status_code != 206 or content_range is None:
            # Upstream ignored the range: what it sent is already the whole answer
            # when the client asked for everything; otherwise ask again as asked.
            if range_header is None and upstream.status_code == 200:
                return _relay(upstream), _pick_headers(upstream.headers, _STREAM_RESPONSE_HEADERS), 200
            await upstream.aclose()
            return await self._proxy_single(info, range_header, fmt, recording)

        total = int(content_range.group(3))
        last = total - 1 if end is None else min(end, total - 1)
        headers = {
            "Content-Type": upstream.headers.get("Content-Type", info.content_type),
            "Content-Length": str(last - start + 1),
            "Accept-Ranges": "bytes",
        }
        if range_header is not None:
            headers["Content-Range"] = f"bytes {start}-{last}/{total}"

        async def _chunks() -> AsyncIterator[bytes]:
            response: httpx.Response | None = upstream
            position = start
            try:
                while response is not None:
                    received = 0
                    async for chunk in response.aiter_bytes(_PROXY_CHUNK_SIZE):
                        received += len(chunk)
                        yield chunk
                    await response.aclose()
                    response = None
                    position += received
                    if position > last or received == 0:
                        break
                    # Re-resolve per range: a URL refreshed by _open_upstream after a
                    # 403 is in the cache, not in this closure's `info`.
                    current = await self._resolve(video_id, title, artist, fmt)
                    chunk_end = min(position + _UPSTREAM_RANGE_BYTES - 1, last)
                    response = await self._open_upstream("GET", current, f"bytes={position}-{chunk_end}", fmt, recording)
            finally:
                if response is not None:
                    await response.aclose()

        return _chunks(), headers, 206 if range_header is not None else 200

    async def _proxy_single(
        self, info: StreamInfo, range_header: str | None, fmt: str, recording: PlaybackRecording | None
    ) -> tuple[AsyncIterator[bytes], dict[str, str], int]:
        """Relay one upstream request as is (no splitting into ranges)."""
        upstream = await self._open_upstream("GET", info, range_header, fmt, recording)
        return _relay(upstream), _pick_headers(upstream.headers, _STREAM_RESPONSE_HEADERS), upstream.status_code

    async def proxy_head(
        self,
        video_id: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        fmt: str = "opus",
    ) -> dict[str, str]:
        """Return metadata headers for *video_id* without a body."""
        info = await self._resolve(video_id, title, artist, fmt)
        upstream = await self._open_upstream("HEAD", info, None, fmt)
        try:
            return _pick_headers(upstream.headers, _HEAD_RESPONSE_HEADERS)
        finally:
            await upstream.aclose()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _resolve(self, video_id: str, title: str | None, artist: str | None, fmt: str) -> StreamInfo:
        """Return cached info for *video_id*, extracting on a miss."""
        cache_key = f"{video_id}:{fmt}"
        info = self._cache.get_by_video_id(cache_key)
        if info is None:
            info = (await self._extract_by_video_id(video_id, fmt)).with_metadata(title, artist)
            info = replace(info, video_id=cache_key) # Hack to store in cache correctly
            self._cache.put(info)
            return replace(info, video_id=video_id)
        return replace(info.with_metadata(title, artist), video_id=video_id)

    async def _open_upstream(
        self,
        method: str,
        info: StreamInfo,
        range_header: str | None = None,
        fmt: str = "opus",
        recording: PlaybackRecording | None = None,
    ) -> httpx.Response:
        """Open the upstream audio URL.

        On 401/403/410 (expired or invalidated URL) the cache entry is evicted,
        a fresh URL is extracted once and the request retried.  Any other
        4xx/5xx raises ``httpx.HTTPStatusError``.
        """
        for attempt in (1, 2):
            req = self._http.build_request(
                method, info.audio_url, headers=_upstream_headers(info, range_header)
            )
            # googlevideo answers 302 to hand the request to another edge node.
            # httpx does not follow redirects by default, and a 3xx passes the
            # >= 400 check below, so the client would receive the redirect's
            # empty HTML body as "audio".
            upstream = await self._http.send(req, stream=True, follow_redirects=True)

            if upstream.status_code in _UPSTREAM_RETRY_STATUSES and attempt == 1:
                await upstream.aclose()
                logger.warning(
                    "Upstream %s returned %s for cached audio URL (%s); re-extracting",
                    method,
                    upstream.status_code,
                    info.video_id,
                )
                self._cache.evict(f"{info.video_id}:{fmt}")
                fresh = await self._extract_by_video_id(info.video_id, fmt)
                fresh_info = fresh.with_metadata(info.title, info.artist)
                self._cache.put(replace(fresh_info, video_id=f"{info.video_id}:{fmt}"))
                info = fresh_info
                continue

            if upstream.status_code >= 400:
                await upstream.aclose()
                self._cache.evict(f"{info.video_id}:{fmt}")
                raise httpx.HTTPStatusError(
                    f"Upstream returned {upstream.status_code}",
                    request=req,
                    response=upstream,
                )
            if recording is not None:
                valid_id = re.fullmatch(r"[A-Za-z0-9_-]{11}", info.source_video_id)
                recording.observe("yt:" + info.source_video_id if valid_id else None)
            return upstream

        raise AssertionError("unreachable")  # pragma: no cover

    async def _extract_by_video_id(self, video_id: str, fmt: str) -> StreamInfo:
        key = f"{video_id}:{fmt}"
        task = self._inflight_extractions.get(key)
        if task is None:
            task = asyncio.create_task(self._extract_uncached(video_id, fmt))
            self._inflight_extractions[key] = task

            def remove_finished(done: asyncio.Task[StreamInfo]) -> None:
                if self._inflight_extractions.get(key) is done:
                    self._inflight_extractions.pop(key, None)

            task.add_done_callback(remove_finished)
        return await asyncio.shield(task)

    async def _extract_uncached(self, video_id: str, fmt: str) -> StreamInfo:
        original = video_id.startswith("ytv-")
        source_id = video_id[4:] if original else video_id
        result = await self._run_blocking(_YtDlp.extract_video, source_id, fmt, what="extraction")
        if result is None:
            raise ValueError(f"Could not extract audio for video {video_id}")

        if not original and _MV_REGEX.search(result.source_title) and not _KARAOKE_REGEX.search(result.source_title):
            result = await self._upgrade_mv_to_audio(result, fmt)
        remember_duration(video_id, result.duration_s)
        return replace(result, video_id=video_id) if original else result

    async def _upgrade_mv_to_audio(self, mv: StreamInfo, fmt: str) -> StreamInfo:
        """Try to swap an MV's audio URL for the matching studio track's.

        The studio track must be the same recording: a candidate of a very
        different length (an extended cut, a full-album upload) is left alone.
        """
        clean_title = _clean_mv_title(mv.source_title)
        if mv.source_artist and mv.source_artist.lower() not in clean_title.lower():
            query = f"{mv.source_artist} {clean_title}".strip()
        else:
            query = clean_title

        try:
            candidates = await self._candidate_ids(query, mv.duration_s)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to find clean audio for MV %s: %s", mv.video_id, exc)
            return mv

        for video_id in candidates[:2]:
            if video_id == mv.video_id:
                return mv
            try:
                clean = await self._run_blocking(
                    _YtDlp.extract_video, video_id, fmt, what="extraction"
                )
            except Exception as exc:  # noqa: BLE001 - keep the MV
                logger.debug("Could not extract clean audio %s: %s", video_id, exc)
                continue
            if clean is None:
                continue
            if not _duration_matches(clean.duration_s, mv.duration_s):
                logger.info(
                    "Kept MV %s (%ss): candidate %s is %ss",
                    mv.video_id, mv.duration_s, video_id, clean.duration_s,
                )
                continue

            logger.info(
                "Upgraded MV %s (%r) to studio audio %s (%r)",
                mv.video_id, mv.source_title, clean.video_id, clean.source_title,
            )
            # Keep the requested video_id so the caller's URL stays stable.
            return replace(
                clean,
                video_id=mv.video_id,
                thumbnail=clean.thumbnail or mv.thumbnail,
            )
        return mv

    @staticmethod
    async def _run_blocking(fn: Callable[..., T], *args: object, what: str) -> T:
        """Run a blocking yt-dlp call in a worker thread with a timeout."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args), timeout=_EXTRACT_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            raise ValueError(f"YouTube Music {what} timed out") from exc


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _upstream_headers(info: StreamInfo, range_header: str | None = None) -> dict[str, str]:
    headers = {"User-Agent": info.http_headers.get("User-Agent") or _DEFAULT_USER_AGENT}
    if range_header:
        headers["Range"] = range_header
    return headers


def _parse_range(header: str | None) -> tuple[int, int | None] | None:
    """`bytes=a-` or `bytes=a-b` as (a, b or None); None for anything else."""
    match = _RANGE_REQUEST.match((header or "").strip())
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2)) if match.group(2) else None
    return None if end is not None and end < start else (start, end)


async def _relay(upstream: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_bytes(_PROXY_CHUNK_SIZE):
            yield chunk
    finally:
        await upstream.aclose()


def _pick_headers(source: httpx.Headers, keys: tuple[str, ...]) -> dict[str, str]:
    return {k: v for k in keys if (v := source.get(k))}
