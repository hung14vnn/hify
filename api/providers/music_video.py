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
from pathlib import Path

from fastapi.responses import FileResponse
from yt_dlp import YoutubeDL

from config import settings
from errors import SubsonicError

logger = logging.getLogger("music")

_HLS_TTL = 900.0          # drop a session dir 15 min after its last access
_HLS_JANITOR_S = 20.0
_HLS_STALL_S = 60.0       # playlist not growing this long means ffmpeg is stuck
# YouTube googlevideo drops connections mid-stream; without these ffmpeg either
# stops early (clean EOF at ~40 s) or hangs forever holding the session.
_INPUT_OPTS = [
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-reconnect_at_eof", "1",
    "-reconnect_delay_max", "5",
    "-rw_timeout", "15000000",
]
_MV_HINTS = ("official", "music video", "m/v", "mv", "video", "vevo")
_BAD_HINTS = ("live", "cover", "karaoke", "lyrics", "remix", "sped up", "nightcore", "instrumental")


def _rank(candidates: list[dict], title: str, duration: float | None) -> str | None:
    title_low = (title or "").lower()
    best_id = None
    best_score = -1e9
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
        score = 0.0
        if "official" in low:
            score += 3
        if "vevo" in low or "vevo" in channel:
            score += 2
        if any(h in low for h in _MV_HINTS):
            score += 1
        if title_low and title_low in low:
            score += 2
        if any(b in low for b in _BAD_HINTS):
            score -= 5
        if duration and cand is not None:
            score -= abs(cand - float(duration)) / 20.0
        if score > best_score:
            best_score, best_id = score, vid
    return best_id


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

    async def hls_playlist(self, song_id: str, height: int, api_key: str) -> str:
        if not settings.music_video_enabled:
            raise SubsonicError(70, "Music videos are disabled")
        height = min(max(height, 240), 1080)
        folder = await self._ensure_hls(song_id, height)
        index = folder / "index.m3u8"
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 25.0
        while not index.is_file() and loop.time() < deadline:
            await asyncio.sleep(0.3)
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
            await asyncio.sleep(0.2)
        if not path.is_file():
            raise SubsonicError(70, "Segment not ready")
        info = self._hls.get(key)
        if info:
            info["touched"] = time.monotonic()
        return FileResponse(path, media_type="video/mp2t")

    async def _ensure_hls(self, song_id: str, height: int) -> Path:
        key = f"{_safe_key(song_id)}_{height}"
        info = self._hls.get(key)
        if info and info["proc"].returncode is None:
            info["touched"] = time.monotonic()
            return Path(info["dir"])
        lock = self._hls_locks.setdefault(key, asyncio.Lock())
        async with lock:
            info = self._hls.get(key)
            if info and info["proc"].returncode is None:
                return Path(info["dir"])
            meta = await self._stream.song_meta(song_id)
            if meta is None:
                raise SubsonicError(70, "Song not found")
            artist = self._artist(meta)
            title = str(meta.get("title") or "")
            duration = meta.get("duration")
            candidates = await self._yt.search_videos(f"{artist} {title} official music video".strip(), 8)
            video_id = _rank(candidates, title, duration)
            if not video_id:
                raise SubsonicError(70, "No music video found")
            streams = await asyncio.to_thread(self._resolve_streams, video_id, height)
            if streams is None:
                raise SubsonicError(70, "Music video unavailable")
            vurl, aurl, mv_duration = streams
            folder = self.hls_dir / key
            folder.mkdir(parents=True, exist_ok=True)
            for stale in folder.glob("*"):
                try:
                    stale.unlink()
                except OSError:
                    pass
            env = dict(os.environ)
            if settings.outbound_proxy:
                for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
                    env[name] = settings.outbound_proxy
            cmd = [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "warning",
                *_INPUT_OPTS, "-i", vurl,
                *_INPUT_OPTS, "-i", aurl,
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "event",
                "-hls_segment_filename", str(folder / "seg_%05d.ts"),
                str(folder / "index.m3u8"),
            ]
            try:
                log_fh = open(folder / "ffmpeg.log", "w")
            except OSError:
                log_fh = None
            proc = await asyncio.create_subprocess_exec(
                *cmd, env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=log_fh if log_fh is not None else asyncio.subprocess.DEVNULL,
            )
            expected = mv_duration if isinstance(mv_duration, (int, float)) else duration
            expected = float(expected) if isinstance(expected, (int, float)) else None
            self._hls[key] = {
                "proc": proc, "dir": str(folder), "touched": time.monotonic(),
                "watch": asyncio.create_task(self._watch(key, proc, log_fh, folder, expected)),
            }
            return folder

    async def _watch(self, key: str, proc, log_fh, folder: Path, expected: float | None) -> None:
        """Report how a session ended: rc plus produced vs expected duration."""
        try:
            rc = await proc.wait()
        finally:
            if log_fh is not None:
                log_fh.close()
        produced = self._playlist_seconds(folder / "index.m3u8")
        if rc != 0:
            logger.warning("music video: hls session %s ffmpeg rc=%s after %.0fs", key, rc, produced)
        elif expected and produced < expected - 5:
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

    def _resolve_streams(self, video_id: str, height: int) -> tuple[str, str, float | None] | None:
        base: dict[str, object] = {
            "quiet": True, "no_warnings": True, "noplaylist": True,
            "skip_download": True, "js_runtimes": {"node": {}},
        }
        if settings.outbound_proxy:
            base["proxy"] = settings.outbound_proxy
        url = f"https://www.youtube.com/watch?v={video_id}"
        fmt = (
            f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba[ext=m4a]/bv*+ba"
        )
        try:
            with YoutubeDL({**base, "format": fmt}) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("music video: hls resolve failed for %s: %s", video_id, exc)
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
            if now - info.get("touched", now) <= _HLS_TTL:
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
                    if wall - entry.stat().st_mtime > _HLS_TTL:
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
