"""Music video resolver (720p-first).

Prefer YouTube's progressive muxed mp4 (≤720p, H.264) and proxy it with Range —
instant, no download/merge/cache. Only when no progressive mp4 exists does it
fall back to downloading + merging, cached on disk.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
from pathlib import Path

from fastapi.responses import FileResponse, StreamingResponse
from yt_dlp import YoutubeDL

from config import settings
from errors import SubsonicError

logger = logging.getLogger("music")

_CHUNK = 256 * 1024
_HLS_TTL = 900.0          # drop a session dir 15 min after its last access
_HLS_JANITOR_S = 120.0
_MV_HINTS = ("official", "music video", "m/v", "mv", "video", "vevo")
_BAD_HINTS = ("live", "cover", "karaoke", "lyrics", "remix", "sped up", "nightcore", "instrumental")


def _serve(path: Path, range_header: str | None) -> StreamingResponse:
    total = path.stat().st_size
    headers = {
        "Content-Type": "video/mp4",
        "Content-Encoding": "identity",
        "Accept-Ranges": "bytes",
    }
    start, end = 0, total - 1
    status = 200
    match = re.match(r"^bytes=(\d+)-(\d*)$", (range_header or "").strip())
    if match:
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else total - 1
        if end >= total:
            end = total - 1
        if start >= total or start > end:
            return StreamingResponse(iter(()), status_code=416,
                                     headers={"Content-Range": f"bytes */{total}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    length = end - start + 1
    headers["Content-Length"] = str(length)

    def body():
        with open(path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(body(), status_code=status, headers=headers, media_type="video/mp4")


def _rank(candidates: list[dict], title: str, duration: float | None) -> str | None:
    title_low = (title or "").lower()
    best_id = None
    best_score = -1e9
    for item in candidates:
        vid = item.get("id")
        if not vid:
            continue
        low = str(item.get("title") or "").lower()
        score = 0.0
        if any(h in low for h in _MV_HINTS):
            score += 3
        if "official" in low:
            score += 2
        if title_low and title_low in low:
            score += 2
        if any(b in low for b in _BAD_HINTS):
            score -= 5
        cand = item.get("duration")
        if duration and isinstance(cand, (int, float)):
            score -= abs(float(cand) - float(duration)) / 30.0
            if abs(float(cand) - float(duration)) > 90:
                score -= 3
        if score > best_score:
            best_score, best_id = score, vid
    if best_id and best_score >= 0:
        return best_id
    return candidates[0].get("id") if candidates else None


def _safe_key(song_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", song_id) or "video"


class MusicVideoService:
    def __init__(self, stream_service, ytmusic) -> None:
        self._stream = stream_service
        self._yt = ytmusic
        self.dir = Path(settings.video_cache_dir)
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self.max_bytes = int(settings.video_cache_max_gb * 1024**3)
        self._locks: dict[str, asyncio.Lock] = {}
        self.hls_dir = self.dir / "hls"
        try:
            self.hls_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._hls: dict[str, dict] = {}
        self._hls_locks: dict[str, asyncio.Lock] = {}

    async def stream(self, song_id: str, max_height: int, range_header: str | None) -> StreamingResponse:
        if not settings.music_video_enabled:
            raise SubsonicError(70, "Music videos are disabled")
        meta = await self._stream.song_meta(song_id)
        if meta is None:
            raise SubsonicError(70, "Song not found")
        artist = self._artist(meta)
        title = str(meta.get("title") or "")
        duration = meta.get("duration")
        height = min(max_height or settings.video_max_height, 720)

        query = f"{artist} {title} official music video".strip()
        try:
            candidates = await self._yt.search_videos(query, 8)
        except Exception as exc:  # noqa: BLE001
            logger.warning("music video: search failed for %s: %s", title, exc)
            candidates = []
        video_id = _rank(candidates, title, duration)
        if not video_id:
            raise SubsonicError(70, "No music video found")

        # Fast path: progressive muxed mp4 (no merge, no cache).
        direct = await asyncio.to_thread(self._resolve_direct, video_id, height)
        if direct is not None:
            url, ua = direct
            extra = {"User-Agent": ua} if ua else None
            return await self._stream._proxy_direct(url, range_header, "video/mp4", extra)

        # Fallback: download + merge to a cached mp4.
        key = re.sub(r"[^A-Za-z0-9_-]", "", song_id) or "video"
        path = self.dir / f"{key}-{height}.mp4"
        if not path.is_file():
            lock = self._locks.setdefault(key, asyncio.Lock())
            async with lock:
                if not path.is_file():
                    ok = await asyncio.to_thread(self._fetch, video_id, height, path)
                    if not ok:
                        raise SubsonicError(70, "Music video unavailable")
        return _serve(path, range_header)

    async def hls_playlist(self, song_id: str, height: int, api_key: str) -> str:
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
            vurl, aurl = streams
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
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", vurl, "-i", aurl,
                "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "event",
                "-hls_segment_filename", str(folder / "seg_%05d.ts"),
                str(folder / "index.m3u8"),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, env=env,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            self._hls[key] = {"proc": proc, "dir": str(folder), "touched": time.monotonic()}
            return folder

    def _resolve_streams(self, video_id: str, height: int) -> tuple[str, str] | None:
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
        return vurl, aurl

    def _resolve_direct(self, video_id: str, height: int) -> tuple[str, str] | None:
        opts: dict[str, object] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "skip_download": True,
            "js_runtimes": {"node": {}},
            "format": (
                f"best[ext=mp4][vcodec^=avc1][acodec!=none][height<={height}]/"
                f"best[ext=mp4][acodec!=none][height<={height}]/"
                f"best[acodec!=none][height<={height}]"
            ),
        }
        if settings.outbound_proxy:
            opts["proxy"] = settings.outbound_proxy
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("music video: no progressive format for %s: %s", video_id, exc)
            return None
        if not isinstance(info, dict) or not info.get("url"):
            return None
        ua = str((info.get("http_headers") or {}).get("User-Agent") or "")
        return str(info["url"]), ua

    def _fetch(self, video_id: str, height: int, path: Path) -> bool:
        self._evict(path)
        opts: dict[str, object] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "noprogress": True,
            "js_runtimes": {"node": {}},
            "format": (
                f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
                f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
                f"b[height<={height}][ext=mp4]/b[height<={height}]/b"
            ),
            "merge_output_format": "mp4",
            "outtmpl": str(path.with_suffix("")) + ".%(ext)s",
        }
        if settings.outbound_proxy:
            opts["proxy"] = settings.outbound_proxy
        try:
            with YoutubeDL(opts) as ydl:
                ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("music video: merge failed for %s: %s", video_id, exc)
            return False
        return path.is_file()

    def _evict(self, keep: Path) -> None:
        if self.max_bytes <= 0:
            return
        files: list[tuple[float, int, Path]] = []
        try:
            for entry in os.scandir(self.dir):
                if entry.is_file():
                    st = entry.stat()
                    files.append((st.st_mtime, st.st_size, Path(entry.path)))
        except OSError:
            return
        total = sum(f[1] for f in files)
        if total <= self.max_bytes:
            return
        for _mtime, size, f in sorted(files):
            if total <= self.max_bytes:
                break
            if f == keep:
                continue
            try:
                f.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass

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
        for key, info in list(self._hls.items()):
            if now - info.get("touched", now) <= _HLS_TTL:
                continue
            proc = info.get("proc")
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            shutil.rmtree(info["dir"], ignore_errors=True)
            self._hls.pop(key, None)
        wall = time.time()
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
