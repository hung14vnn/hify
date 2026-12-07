"""Music videos (YouTube via yt-dlp → server-side ffmpeg HLS remux).

The MPD/HLS playlist + segments are proxied through us because YouTube's
googlevideo URLs are bound to the server's egress IP (the VPN). ffmpeg reads
both streams through that proxy and copies them into HLS segments that hls.js
plays in the browser.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path

from fastapi.responses import FileResponse
from yt_dlp import YoutubeDL

from config import settings
from errors import SubsonicError
from providers.ytmusic_stream_service import (
    _BOT_CHECK_FALLBACK_CLIENTS,
    _YDL_BASE_OPTIONS,
    _is_bot_check,
)

logger = logging.getLogger("music")

_HLS_IDLE_S = 120.0       # drop a session this long after its last playlist/segment read
_HLS_ORPHAN_S = 900.0     # sweep untracked dirs after 15 min
_HLS_JANITOR_S = 20.0
_HLS_STALL_S = 60.0       # playlist not growing this long means ffmpeg is stuck
_HLS_MAX_ATTEMPTS = 3     # one fresh spawn plus up to two resumes
_VIDEO_ID_TTL_S = 6 * 3600.0
# YouTube googlevideo drops connections mid-stream; without these ffmpeg either
# stops early (clean EOF at ~40 s) or hangs forever holding the session.
_INPUT_OPTS = [
    "-fflags", "+nobuffer",
    "-analyzeduration", "1000000",
    "-probesize", "1000000",
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-reconnect_at_eof", "1",
    "-reconnect_delay_max", "5",
    "-rw_timeout", "15000000",
]
_MV_HINTS = ("music video", "m/v", "mv", "official video", "vevo")
# Things that are not a music video: lyric/audio uploads, covers, live takes…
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
        self.dir = Path(settings.video_cache_dir)
        self.hls_dir = self.dir / "hls"
        try:
            self.hls_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._hls: dict[str, dict] = {}
        self._hls_locks: dict[str, asyncio.Lock] = {}
        self._video_ids: dict[str, tuple[float, str, float | None]] = {}

    async def hls_playlist(self, song_id: str, height: int, api_key: str) -> str:
        if not settings.music_video_enabled:
            raise SubsonicError(70, "Music videos are disabled")
        height = min(max(height, 240), 1080)
        folder = await self._ensure_hls(song_id, height)
        index = folder / "index.m3u8"
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 25.0
        while not index.is_file() and loop.time() < deadline:
            await asyncio.sleep(0.1)
        if not index.is_file():
            raise SubsonicError(70, "Music video is preparing")
        suffix = f"?apiKey={api_key}" if api_key else ""
        out = []
        for line in index.read_text().splitlines():
            out.append(line if (not line or line.startswith("#")) else f"{line}{suffix}")
        return "\n".join(out)

    async def hls_segment(self, song_id: str, height: int, name: str) -> FileResponse:
        height = min(max(height, 240), 1080)
        if not re.fullmatch(r"seg_\d{5}\.ts", name):
            raise SubsonicError(70, "Bad segment")
        key = f"{_safe_key(song_id)}_{height}"
        path = self.hls_dir / key / name
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 8.0
        while not path.is_file() and loop.time() < deadline:
            await asyncio.sleep(0.1)
        if not path.is_file():
            raise SubsonicError(70, "Segment not ready")
        info = self._hls.get(key)
        if info:
            info["touched"] = time.monotonic()
        return FileResponse(path, media_type="video/mp2t")

    async def _ensure_hls(self, song_id: str, height: int) -> Path:
        key = f"{_safe_key(song_id)}_{height}"
        info = self._hls.get(key)
        if info and (info["proc"].returncode is None or info.get("complete")):
            info["touched"] = time.monotonic()
            return Path(info["dir"])
        lock = self._hls_locks.setdefault(key, asyncio.Lock())
        async with lock:
            info = self._hls.get(key)
            if info and (info["proc"].returncode is None or info.get("complete")):
                info["touched"] = time.monotonic()
                return Path(info["dir"])
            folder = self.hls_dir / key
            video_id = info.get("video_id") if info else None
            expected = info.get("expected") if info else None
            attempts = info.get("attempts", 1) if info else 0
            produced = self._playlist_seconds(folder / "index.m3u8") if info else 0.0
            # ffmpeg gave up mid-stream: append from where it stopped instead of
            # wiping the playlist and restarting the video from the beginning.
            resume = bool(info and video_id and produced > 5 and attempts < _HLS_MAX_ATTEMPTS)
            duration = None
            if resume:
                start_number = self._next_seg(folder / "index.m3u8")
                attempts += 1
                logger.info("music video: resuming %s at %.0fs (attempt %s)", key, produced, attempts)
            else:
                duration = None
                cached_vid = self._video_ids.get(song_id)
                if cached_vid and time.monotonic() < cached_vid[0]:
                    video_id, duration = cached_vid[1], cached_vid[2]
                elif song_id.startswith("ytv-") and re.fullmatch(r"[A-Za-z0-9_-]{11}", song_id[4:]):
                    video_id = song_id[4:]
                else:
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
                attempts = 1
                produced = 0.0
                expected = None
                folder.mkdir(parents=True, exist_ok=True)
                for stale in folder.glob("*"):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
            streams = await asyncio.to_thread(self._resolve_streams, video_id, height)
            if streams is None:
                raise SubsonicError(70, "Music video unavailable")
            vurl, aurl, mv_duration, vcodec, acodec = streams
            if isinstance(mv_duration, (int, float)):
                expected = float(mv_duration)
            elif expected is None and isinstance(duration, (int, float)):
                expected = float(duration)
            env = dict(os.environ)
            if settings.outbound_proxy:
                for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
                    env[name] = settings.outbound_proxy
            input_opts = list(_INPUT_OPTS)
            if resume:
                input_opts += ["-ss", f"{produced:.3f}"]
            # MPEG-TS HLS requires H.264 video and AAC audio; only stream-copy
            # when yt-dlp gave us compatible codecs, otherwise transcode so the
            # browser never gets an unplayable black video track.
            v_enc = (
                ["-c:v", "copy"]
                if vcodec.startswith(("avc", "h264"))
                else ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
            )
            a_enc = (
                ["-c:a", "copy"]
                if acodec.startswith(("mp4a", "aac"))
                else ["-c:a", "aac", "-b:a", "192k"]
            )
            hls_flags = "append_list+temp_file" if resume else "temp_file"
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "warning",
                *input_opts, "-i", vurl,
                *input_opts, "-i", aurl,
                "-map", "0:v:0", "-map", "1:a:0", *v_enc, *a_enc,
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "event",
                "-hls_flags", hls_flags,
            ]
            if resume:
                cmd += [
                    "-start_number", str(start_number),
                    "-output_ts_offset", f"{produced:.3f}",
                ]
            cmd += ["-hls_segment_filename", str(folder / "seg_%05d.ts"), str(folder / "index.m3u8")]
            try:
                log_fh = open(folder / "ffmpeg.log", "a")
                log_fh.write(f"--- attempt {attempts} resume={resume} produced={produced:.1f}s ---\n")
                log_fh.flush()
            except OSError:
                log_fh = None
            proc = await asyncio.create_subprocess_exec(
                *cmd, env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=log_fh if log_fh is not None else asyncio.subprocess.DEVNULL,
            )
            self._hls[key] = {
                "proc": proc, "dir": str(folder), "touched": time.monotonic(),
                "video_id": video_id, "attempts": attempts, "expected": expected,
                "complete": False,
                "watch": asyncio.create_task(self._watch(key, proc, log_fh, folder, expected)),
            }
            return folder

    async def _watch(self, key: str, proc, log_fh, folder: Path, expected: float | None) -> None:
        """Record how a session ended; the next playlist request resumes it."""
        try:
            rc = await proc.wait()
        finally:
            if log_fh is not None:
                log_fh.close()
        produced = self._playlist_seconds(folder / "index.m3u8")
        complete = rc == 0 and (expected is None or produced >= expected - 5)
        info = self._hls.get(key)
        if info is not None and info.get("proc") is proc:
            info["produced"] = produced
            info["complete"] = complete
        if rc != 0:
            logger.warning("music video: hls session %s ffmpeg rc=%s after %.0fs", key, rc, produced)
        elif not complete:
            logger.warning(
                "music video: hls session %s truncated at %.0fs of %.0fs", key, produced, expected
            )
        else:
            logger.info("music video: hls session %s done (%.0fs)", key, produced)

    @staticmethod
    def _playlist_seconds(index: Path) -> float:
        try:
            text = index.read_text()
        except OSError:
            return 0.0
        return sum(float(m) for m in re.findall(r"#EXTINF:([\d.]+)", text))

    @staticmethod
    def _next_seg(index: Path) -> int:
        try:
            names = re.findall(r"seg_(\d{5})\.ts", index.read_text())
        except OSError:
            return 0
        return int(names[-1]) + 1 if names else 0

    def _resolve_streams(
        self, video_id: str, height: int
    ) -> tuple[str, str, float | None, str, str] | None:
        url = f"https://www.youtube.com/watch?v={video_id}"
        fmt = (
            f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba[ext=m4a]/bv*+ba"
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
                logger.warning("music video: hls resolve failed for %s: %s", video_id, exc)
                return None
        vurl = aurl = None
        vcodec = acodec = ""
        for part in (info.get("requested_formats") or []) if isinstance(info, dict) else []:
            if not isinstance(part, dict) or not part.get("url"):
                continue
            if vurl is None and part.get("vcodec") not in (None, "none"):
                vurl = str(part["url"])
                vcodec = str(part.get("vcodec") or "").lower()
            if aurl is None and part.get("acodec") not in (None, "none"):
                aurl = str(part["url"])
                acodec = str(part.get("acodec") or "").lower()
        if not vurl or not aurl:
            return None
        raw_dur = info.get("duration") if isinstance(info, dict) else None
        mv_duration = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
        return vurl, aurl, mv_duration, vcodec, acodec

    async def janitor(self) -> None:
        while True:
            try:
                await asyncio.sleep(_HLS_JANITOR_S)
                self._sweep_hls()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("music video janitor: %s", exc)

    def _sweep_hls(self) -> None:
        now = time.monotonic()
        wall = time.time()
        for key, info in list(self._hls.items()):
            proc = info.get("proc")
            if proc is not None and proc.returncode is None:
                try:
                    idle = wall - (Path(info["dir"]) / "index.m3u8").stat().st_mtime
                except OSError:
                    idle = 0.0
                if idle > _HLS_STALL_S:
                    logger.warning("music video: hls session %s stalled %.0fs, killing", key, idle)
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
            if now - info.get("touched", now) <= _HLS_IDLE_S:
                continue
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            shutil.rmtree(info["dir"], ignore_errors=True)
            self._hls.pop(key, None)
        try:
            for entry in os.scandir(self.hls_dir):
                if not entry.is_dir() or entry.name in self._hls:
                    continue
                try:
                    if wall - entry.stat().st_mtime > _HLS_ORPHAN_S:
                        shutil.rmtree(entry.path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass

    @staticmethod
    def _artist(song: dict) -> str:
        artists = song.get("artists")
        if isinstance(artists, list) and artists:
            first = artists[0]
            if isinstance(first, dict) and first.get("name"):
                return str(first["name"])
        return str(song.get("artist") or "")
