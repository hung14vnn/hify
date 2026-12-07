"""Music videos (YouTube via yt-dlp -> bounded-Range media proxy)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata

from fastapi.responses import StreamingResponse
from yt_dlp import YoutubeDL

from config import settings
from errors import SubsonicError
from providers.ytmusic_stream_service import (
    _BOT_CHECK_FALLBACK_CLIENTS,
    _YDL_BASE_OPTIONS,
    _is_bot_check,
)

logger = logging.getLogger("music")

_VIDEO_ID_TTL_S = 6 * 3600.0
_STREAM_URL_TTL_S = 3600.0
_MEDIA_CHUNK_BYTES = 4 * 1024 * 1024
_FORWARDED_MEDIA_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges")
_MV_HINTS = ("music video", "m/v", "mv", "official video", "vevo")
# Things that are not a music video: lyric/audio uploads, covers, live takes...
# ("visualizer" is NOT here: V-Pop acts release the official video as one.)
_NOT_MV_RE = re.compile(
    r"\b(lyrics?|audio|art track|topic|cover|karaoke|live|remix|reaction|"
    r"sped up|slowed|nightcore|instrumental|8d|reverb)\b"
)
_TITLE_STOP = {"the", "a", "an", "and", "of", "feat", "ft", "x", "vs", "prod"}


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _rank(
    candidates: list[dict], title: str, duration: float | None, artist: str = ""
) -> str | None:
    title_low = (title or "").lower()
    artist_norm = _norm((artist or "").split(",")[0])
    want_tokens = {t for t in _norm(title).split() if t not in _TITLE_STOP}
    items: list[tuple[float, str, bool, bool]] = []
    for item in candidates:
        vid = item.get("id")
        if not vid:
            continue
        low = str(item.get("title") or "").lower()
        channel = str(item.get("channel") or "").lower()
        raw = item.get("duration")
        cand = float(raw) if isinstance(raw, (int, float)) else None
        # Drop Shorts / clips and videos whose length cannot be this song.
        if cand is not None:
            if cand < 45:
                continue
            if duration and (cand < float(duration) * 0.6 or cand > float(duration) * 1.6 + 40):
                continue
        elif duration:
            continue
        # Never pick a different song: the video title must name this track.
        relevant = not want_tokens or want_tokens <= set(_norm(low).split())
        score = 0.0
        if "official" in low:
            score += 2
        if any(h in low for h in _MV_HINTS):
            score += 3
        if "vevo" in low or "vevo" in channel:
            score += 2
        if title_low and title_low in low:
            score += 2
        if artist_norm and artist_norm in _norm(channel):
            score += 2
        if duration and cand is not None:
            score -= abs(cand - float(duration)) / 20.0
        # "Artist - Topic" channels are auto-generated album audio, never MVs.
        is_not_mv = channel.endswith("- topic") or bool(_NOT_MV_RE.search(low))
        items.append((score, vid, relevant, is_not_mv))
    titled = [it for it in items if it[2]] or items
    pool = [it for it in titled if not it[3]] or titled
    if not pool:
        return None
    return max(pool, key=lambda it: it[0])[1]


def _safe_key(song_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", song_id) or "video"


class MusicVideoService:
    def __init__(self, stream_service, ytmusic) -> None:
        self._stream = stream_service
        self._yt = ytmusic
        self._video_ids: dict[str, tuple[float, str, float | None]] = {}
        self._streams: dict[str, tuple[float, str, str, float | None]] = {}
        self._stream_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _bounded_range(header: str | None) -> str:
        match = re.match(r"^bytes=(\d+)-(\d*)$", (header or "").strip())
        start = int(match.group(1)) if match else 0
        max_end = start + _MEDIA_CHUNK_BYTES - 1
        end = min(int(match.group(2)), max_end) if (match and match.group(2)) else max_end
        return f"bytes={start}-{end}"

    async def _resolve_video_id(self, song_id: str) -> tuple[str, float | None]:
        cached_vid = self._video_ids.get(song_id)
        if cached_vid and time.monotonic() < cached_vid[0]:
            return cached_vid[1], cached_vid[2]
        if song_id.startswith("ytv-") and re.fullmatch(r"[A-Za-z0-9_-]{11}", song_id[4:]):
            return song_id[4:], None
        meta = await self._stream.song_meta(song_id)
        if meta is None:
            raise SubsonicError(70, "Song not found")
        artist = self._artist(meta)
        title = str(meta.get("title") or "")
        duration = meta.get("duration")
        candidates = await self._yt.search_videos(f"{artist} {title} official music video".strip(), 8)
        video_id = _rank(candidates, title, duration, artist)
        if not video_id:
            raise SubsonicError(70, "No music video found")
        self._video_ids[song_id] = (time.monotonic() + _VIDEO_ID_TTL_S, video_id, duration)
        return video_id, duration

    async def _ensure_streams(
        self, song_id: str, height: int, *, force_refresh: bool = False
    ) -> tuple[str, str, float | None]:
        height = min(max(height, 240), 1080)
        key = f"{_safe_key(song_id)}_{height}"
        if not force_refresh:
            cached = self._streams.get(key)
            if cached and time.monotonic() < cached[0]:
                return cached[1], cached[2], cached[3]
        lock = self._stream_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not force_refresh:
                cached = self._streams.get(key)
                if cached and time.monotonic() < cached[0]:
                    return cached[1], cached[2], cached[3]
            video_id, _ = await self._resolve_video_id(song_id)
            streams = await asyncio.to_thread(self._resolve_streams, video_id, height)
            if streams is None:
                raise SubsonicError(70, "Music video unavailable")
            vurl, aurl, mv_duration = streams
            self._streams[key] = (
                time.monotonic() + _STREAM_URL_TTL_S,
                vurl,
                aurl,
                mv_duration,
            )
            return vurl, aurl, mv_duration

    async def media_stream(
        self, song_id: str, height: int, kind: str, range_header: str | None
    ) -> StreamingResponse:
        """Proxy YouTube video/audio streams with 4 MB bounded Range requests."""
        if not settings.music_video_enabled:
            raise SubsonicError(70, "Music videos are disabled")
        if kind not in ("video", "audio"):
            raise SubsonicError(70, "Bad media kind")
        height = min(max(height, 240), 1080)
        http = self._yt._http
        range_val = self._bounded_range(range_header)
        resp = None
        for attempt in range(2):
            vurl, aurl, _ = await self._ensure_streams(
                song_id, height, force_refresh=(attempt > 0)
            )
            target = vurl if kind == "video" else aurl
            req = http.build_request("GET", target, headers={"Range": range_val})
            resp = await http.send(req, stream=True)
            if resp.status_code in (403, 410) and attempt == 0:
                await resp.aclose()
                resp = None
                continue
            break
        if resp is None or resp.status_code >= 400:
            status = resp.status_code if resp is not None else 502
            if resp is not None:
                await resp.aclose()
            raise SubsonicError(70, f"Music video stream error ({status})")
        headers = {"cache-control": "private, max-age=3600"}
        for name in _FORWARDED_MEDIA_HEADERS:
            val = resp.headers.get(name)
            if val:
                headers[name] = val
        headers.setdefault("accept-ranges", "bytes")
        media_type = resp.headers.get("content-type") or (
            "video/mp4" if kind == "video" else "audio/mp4"
        )

        async def body():
            try:
                async for chunk in resp.aiter_bytes(65536):
                    if chunk:
                        yield chunk
            finally:
                await resp.aclose()

        return StreamingResponse(
            body(),
            status_code=resp.status_code,
            headers=headers,
            media_type=media_type,
        )

    def _resolve_streams(self, video_id: str, height: int) -> tuple[str, str, float | None] | None:
        url = f"https://www.youtube.com/watch?v={video_id}"
        fmt = (
            f"bv*[height<={height}][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/bv*+ba"
        )
        base_opts: dict[str, object] = {
            **_YDL_BASE_OPTIONS,
            "extract_flat": False,
            "skip_download": True,
            "format": fmt,
        }
        info = None
        try:
            with YoutubeDL(base_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001
            if _is_bot_check(exc):
                for client in _BOT_CHECK_FALLBACK_CLIENTS:
                    try:
                        with YoutubeDL({
                            **base_opts,
                            "extractor_args": {"youtube": {"player_client": client}},
                        }) as ydl:
                            info = ydl.extract_info(url, download=False)
                        logger.info("music video: bot-check fallback %s succeeded for %s", client, video_id)
                        break
                    except Exception:  # noqa: BLE001
                        continue
            if info is None:
                logger.warning("music video: resolve failed for %s: %s", video_id, exc)
                return None
        vurl = aurl = None
        for part in (info.get("requested_formats") or []) if isinstance(info, dict) else []:
            if not isinstance(part, dict) or not part.get("url"):
                continue
            if vurl is None and part.get("vcodec") not in (None, "none"):
                vurl = str(part["url"])
            if aurl is None and part.get("acodec") not in (None, "none"):
                aurl = str(part["url"])
        if not vurl or not aurl:
            return None
        raw_dur = info.get("duration") if isinstance(info, dict) else None
        mv_duration = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
        return vurl, aurl, mv_duration

    @staticmethod
    def _artist(song: dict) -> str:
        artists = song.get("artists")
        if isinstance(artists, list) and artists:
            first = artists[0]
            if isinstance(first, dict) and first.get("name"):
                return str(first["name"])
        return str(song.get("artist") or "")
