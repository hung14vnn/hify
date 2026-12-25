"""Remote playback: FLAC bridge first, YouTube Music as the fallback."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import unicodedata
from typing import Any, AsyncIterator
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import httpx
from fastapi.responses import StreamingResponse

from config import settings
from errors import SubsonicError
from models import song_from_spotify, song_from_yt
import db
from providers import PlaybackRecording, start_lookup
from providers.flac_bridge import FlacBridge
from providers.flac_cache import CachedFile, FlacCache
from providers.flac_warmer import FlacWarmer
from providers.meta import get_library_song, remember
from providers.spotapi_client import SpotApiClient
from providers.ytmusic_stream_service import YTMusicStreamService, _is_bot_check

logger = logging.getLogger(__name__)

# A DASH flac stream that produced no audio quickly means a dead/expired signed
# URL or the wrong representation; wait this long for ffmpeg's first bytes so
# the caller can fall back to YouTube instead of answering 200 with no body.
_PIPE_START_TIMEOUT_S = 12.0


async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


async def _flac_stream_index(url: str) -> int | None:
    """Tidal Hi-Res MPDs carry AAC representations next to the FLAC one and
    ffmpeg picks the first (AAC), which the flac muxer rejects with an empty
    body. Probe so the flac stream can be mapped explicitly."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index,codec_name", "-of", "csv=p=0", url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
    except (OSError, asyncio.TimeoutError):
        return None
    for line in out.decode(errors="ignore").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) == 2 and parts[0].isdigit() and parts[1] == "flac":
            return int(parts[0])
    return None

_STREAM_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
_MAX_REDIRECTS = 3
_FLAC_HEAD_START_S = 1.5
_FLAC_MAX_WAIT_S = 8.0
# A request the user is waiting on (`fast=1`, the player's own stream) gets only this
# much of the lossless window: a never-resolved track otherwise stays silent for the
# full 8 s whenever the add-on is slow. Prefetched next tracks keep the long window.
_FLAC_QUICK_WAIT_S = 2.5
# A Range-seeking client (BitChord/ExoPlayer) waits this long for the background
# DASH->FLAC cache before falling back to YouTube, which honours Range requests.
_DASH_CACHE_WAIT_S = 10.0


def _content_disposition(artist: str, title: str, content_type: str) -> str:
    ext = "flac" if "flac" in content_type else ("opus" if ("webm" in content_type or "ogg" in content_type) else ("m4a" if "mp4" in content_type else "mp3"))
    name = f"{artist} - {title}".strip(" -") or "track"
    # The plain `filename` must be ASCII: header values are latin-1, and \w alone keeps
    # letters such as "ơ"/"ư", which made every Vietnamese title a 500. Strip the
    # accents for it; the full name still goes in `filename*`.
    folded = unicodedata.normalize("NFKD", name.replace("đ", "d").replace("Đ", "D"))
    folded = folded.encode("ascii", "ignore").decode("ascii")
    safe_ascii = re.sub(r"[^\w\s.-]", "", folded, flags=re.ASCII).strip() or "track"
    filename_ascii = f"{safe_ascii}.{ext}"
    filename_utf8 = quote(f"{name}.{ext}")
    return f'attachment; filename="{filename_ascii}"; filename*=UTF-8\'\'{filename_utf8}'


def _ffmpeg_output(content_type: str, seeking: bool) -> tuple[str, str, str]:
    """(codec, muxer, Content-Type) for an ffmpeg remux, keeping the source codec.

    Every output here restarts its timestamps at 0 after `-ss` (verified with
    ffprobe), which the player relies on to add its own offset.
    - FLAC: a stream copy keeps the source's frame numbers and STREAMINFO, so a seeked
      stream claims to start at the offset with the full length, and browsers disagree
      on the clock. Re-encoding is still bit-exact and ~100x realtime at 24/192.
    - AAC (the lossless source's HIGH, YouTube m4a): copied into ADTS. It used to be
      re-encoded to FLAC, several times the bytes for no quality gain.
    - Opus/Vorbis (YouTube webm): copied into Ogg, which also gets the right length.
    """
    ct = (content_type or "").lower()
    if "flac" in ct:
        return ("flac" if seeking else "copy"), "flac", "audio/flac"
    # YouTube's StreamInfo carries the file extension ("m4a", "webm"), not a MIME type.
    if "mp4" in ct or "aac" in ct or "m4a" in ct:
        return "copy", "adts", "audio/aac"
    if "mpeg" in ct or "mp3" in ct:
        return "copy", "mp3", "audio/mpeg"
    if "webm" in ct or "ogg" in ct or "opus" in ct:
        return "copy", "ogg", "audio/ogg"
    # Unknown codec: a lossless FLAC encode always plays.
    return "flac", "flac", "audio/flac"


def is_ios_user_agent(ua: str | None) -> bool:
    if not ua:
        return False
    low = ua.lower()
    return any(x in low for x in ("iphone", "ipad", "ipod", "cfnetwork", "applecoremedia"))


def _effective_fmt(format_param: str | None, user_agent: str | None) -> str:
    if format_param:
        low = format_param.lower().strip()
        if low in {"m4a", "aac", "mp4"}:
            return "m4a"
        if low in {"opus", "webm", "ogg"}:
            return "opus"
    return "m4a" if is_ios_user_agent(user_agent) else settings.yt_format


def _blocked_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


_VIDEO_NOISE = re.compile(
    r"\b(official|video|audio|lyrics?|mv|m/v|visuali[sz]er|hd|4k|topic)\b", re.I
)


def _plain(value: str) -> str:
    text = unicodedata.normalize("NFKD", value.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _clean_artist(value: str) -> str:
    text = re.sub(r"\s*-\s*topic\s*$", "", value, flags=re.I)
    text = re.sub(r"\s*(vevo|official)\s*$", "", text, flags=re.I)
    return text.strip() or value


def _clean_youtube_title(title: str, artist: str) -> str:
    """Drop video-only noise so the Eclipse search sees the song's real title."""
    text = re.sub(
        r"[(\[][^)\]]*[)\]]",
        lambda match: "" if _VIDEO_NOISE.search(match.group(0)) else match.group(0),
        title,
    )
    parts = [part.strip() for part in re.split(r"\s*[|•]\s*", text) if part.strip()]
    if len(parts) > 1:
        keep = [part for part in parts if not _VIDEO_NOISE.search(part)]
        if keep:
            artists = {_plain(artist), _plain(_clean_artist(artist))}
            without_artist = [part for part in keep if _plain(part) not in artists]
            text = (without_artist or keep)[-1]
        else:
            text = parts[-1]
    return re.sub(r"\s+", " ", text).strip(" -–—") or title


async def _host_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return False
    if settings.allow_private_stream_hosts:
        return True
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
        )
    except OSError:
        return False
    return bool(infos) and not any(_blocked_ip(info[4][0]) for info in infos)


class StreamService:
    def __init__(
        self,
        http: httpx.AsyncClient,
        spotify: SpotApiClient,
        ytmusic: YTMusicStreamService,
        flac: FlacBridge,
        cache: FlacCache | None = None,
        warmer: FlacWarmer | None = None,
    ) -> None:
        self._http = http
        self._spotify = spotify
        self._ytmusic = ytmusic
        self._flac = flac
        self._cache = cache
        self._warmer = warmer
        self._pending_metadata: dict[str, asyncio.Task[dict | None]] = {}
        self._pending_dash_cache: dict[str, asyncio.Task[None]] = {}
        self._dash_cache_sem = asyncio.Semaphore(2)

    def _schedule_dash_cache(self, song_id: str, url: str) -> None:
        if self._cache is None or song_id in self._pending_dash_cache:
            return
        task = asyncio.create_task(self._cache_dash_flac(song_id, url))
        self._pending_dash_cache[song_id] = task
        task.add_done_callback(lambda _t: self._pending_dash_cache.pop(song_id, None))

    async def _await_dash_cache(self, song_id: str, timeout: float) -> CachedFile | None:
        """Bound-wait for the background DASH->FLAC download, then return the cached
        file so a Range client can seek it. The download is never cancelled: a timeout
        just tells the caller to fall back to another seekable source while the cache
        keeps filling for the next play."""
        if self._cache is None:
            return None
        task = self._pending_dash_cache.get(song_id)
        if task is not None:
            await asyncio.wait({task}, timeout=timeout)
        return await self._cache.lookup(song_id)

    async def _cache_dash_flac(self, song_id: str, url: str) -> None:
        if self._cache is None:
            return
        async with self._dash_cache_sem:
            tmp_path = None
            proc = None
            try:
                if await self._cache.lookup(song_id) is not None:
                    return
                if not await _host_allowed(url):
                    return
                self._cache.dir.mkdir(parents=True, exist_ok=True)
                safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", song_id) or "track"
                rel_path = f"{safe_id}.flac"
                final_path = self._cache.dir / rel_path
                tmp_path = self._cache.dir / f".{safe_id}.{uuid4().hex}.tmp.flac"
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    url,
                    "-c:a",
                    "copy",
                    "-f",
                    "flac",
                    str(tmp_path),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=180.0)
                if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    tmp_path.replace(final_path)
                    await self._cache.record(song_id, rel_path)
                    logger.info(
                        "flac cache: cached DASH FLAC for %s (%d KB)",
                        song_id,
                        final_path.stat().st_size // 1024,
                    )
                else:
                    err = (stderr or b"").decode(errors="replace").strip()[:200]
                    logger.warning(
                        "flac cache: DASH remux failed for %s (rc=%s): %s",
                        song_id,
                        proc.returncode,
                        err,
                    )
                    tmp_path.unlink(missing_ok=True)
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("flac cache: DASH cache error for %s: %s", song_id, exc)
                if proc is not None and proc.returncode is None:
                    proc.kill()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    # --- metadata ----------------------------------------------------------

    async def song_meta(self, song_id: str, user_id: str | None = None) -> dict | None:
        cached = get_library_song(song_id, user_id)
        if cached is not None:
            return cached
        # Stream and now-playing requests can arrive together for a cold track.
        task = self._pending_metadata.get(song_id)
        if task is None:
            task = start_lookup(self._pending_metadata, song_id, self._fetch_song_meta(song_id))
        return await asyncio.shield(task)

    async def _fetch_song_meta(self, song_id: str) -> dict | None:
        if song_id.startswith("st-"):
            track_id = song_id[3:]
            if not track_id:
                return None
            track = await self._spotify.get_track(track_id)
            song = song_from_spotify(track)
            remember(song)
            return song
        if song_id.startswith("ytv-"):
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", song_id[4:]):
                return None
            raw = await self._ytmusic.video_meta(song_id[4:])
            return song_from_yt(raw, video=True)
        if song_id.startswith("yt-"):
            video_id = song_id[3:]
            if not video_id:
                return None
            raw = await self._ytmusic.track_meta(video_id)
            if raw is None:
                return None
            return song_from_yt(raw)
        return None

    @staticmethod
    def _artist(song: dict) -> str:
        artists = song.get("artists")
        if isinstance(artists, list) and artists:
            first = artists[0]
            if isinstance(first, dict) and first.get("name"):
                return str(first["name"])
        return str(song.get("artist") or "")

    # --- HTTP proxying -----------------------------------------------------

    async def _open(self, url: str, range_header: str | None) -> tuple[httpx.Response, str]:
        current = url
        for _ in range(_MAX_REDIRECTS + 1):
            if not await _host_allowed(current):
                raise ValueError("blocked host")
            request = self._http.build_request(
                "GET", current, headers={"Range": range_header} if range_header else None
            )
            response = await self._http.send(request, stream=True)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                await response.aclose()
                if not location:
                    raise ValueError("redirect without location")
                current = urljoin(current, location)
                continue
            return response, current
        raise ValueError("too many redirects")

    async def _proxy_direct(
        self,
        url: str,
        range_header: str | None,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> StreamingResponse:
        range_match = re.match(r"^bytes=(\d+)-(\d+)?$", range_header.strip()) if range_header else None
        response, _ = await self._open(url, range_header)
        if response.status_code not in {200, 206}:
            await response.aclose()
            raise SubsonicError(70, "Source returned no audio")
        headers = {
            key: response.headers[key] for key in _STREAM_HEADERS if key in response.headers
        }
        headers.setdefault("Content-Type", content_type)
        headers["Content-Encoding"] = "identity"
        headers["Accept-Ranges"] = "bytes"
        if extra_headers:
            headers.update(extra_headers)

        # If client requested a Range but upstream returned full 200 OK, slice on-the-fly to return 206
        if range_match and response.status_code == 200:
            total_str = response.headers.get("Content-Length")
            total = int(total_str) if total_str and total_str.isdigit() else None
            req_start = int(range_match.group(1))
            req_end = int(range_match.group(2)) if range_match.group(2) else (total - 1 if total else None)

            if req_start > 0 or req_end is not None:
                status_code = 206
                headers["Content-Range"] = f"bytes {req_start}-{req_end if req_end is not None else ''}/{total if total else '*'}"
                if req_end is not None:
                    headers["Content-Length"] = str(req_end - req_start + 1)

                async def slice_body() -> AsyncIterator[bytes]:
                    skipped = 0
                    yielded = 0
                    to_yield = (req_end - req_start + 1) if req_end is not None else None
                    try:
                        async for chunk in response.aiter_bytes():
                            if skipped < req_start:
                                needed = req_start - skipped
                                if len(chunk) <= needed:
                                    skipped += len(chunk)
                                    continue
                                chunk = chunk[needed:]
                                skipped = req_start
                            if to_yield is not None:
                                remaining = to_yield - yielded
                                if remaining <= 0:
                                    break
                                if len(chunk) > remaining:
                                    chunk = chunk[:remaining]
                            yielded += len(chunk)
                            yield chunk
                    finally:
                        await response.aclose()

                return StreamingResponse(
                    slice_body(),
                    status_code=status_code,
                    headers=headers,
                    media_type=headers.get("Content-Type", content_type),
                )

        async def body() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(
            body(),
            status_code=response.status_code,
            headers=headers,
            media_type=headers.get("Content-Type", content_type),
        )

    async def _proxy_ffmpeg(
        self,
        url: str,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        time_offset: float | None = None,
        user_agent: str | None = None,
    ) -> StreamingResponse:
        seeking = bool(time_offset and time_offset > 0)
        is_remote = url.lower().startswith(("http://", "https://"))
        cmd = ["ffmpeg", "-loglevel", "error"]
        if is_remote:
            cmd.extend(["-rw_timeout", "15000000"])
        if user_agent:
            cmd.extend(["-user_agent", user_agent])
        if seeking:
            cmd.extend(["-ss", f"{time_offset:.2f}"])
        codec, muxer, out_type = _ffmpeg_output(content_type, seeking)
        cmd.extend(["-i", url])
        if is_remote and "flac" in out_type:
            index = await _flac_stream_index(url)
            cmd.extend(["-map", f"0:{index}" if index is not None else "0:a:0"])
        cmd.extend([
            "-c:a", codec,
            "-f", muxer,
            "pipe:1",
        ])

        # The process is started (and its first bytes awaited) before the
        # response is returned: a transcode that dies immediately must not turn
        # into a 200 with an empty body the player can only fail on.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            first = await asyncio.wait_for(
                proc.stdout.read(64 * 1024), timeout=_PIPE_START_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            first = b""
        except BaseException:
            await _terminate_proc(proc)
            raise
        if not first:
            await _terminate_proc(proc)
            raise ValueError("ffmpeg produced no audio")

        async def body() -> AsyncIterator[bytes]:
            try:
                yield first
                while True:
                    chunk = await proc.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                pass
            finally:
                await _terminate_proc(proc)

        headers = {
            "Content-Type": out_type,
            "Content-Encoding": "identity",
            "Accept-Ranges": "none",
        }
        if extra_headers:
            headers.update(extra_headers)

        return StreamingResponse(
            body(),
            status_code=200,
            headers=headers,
            media_type=out_type,
        )

    async def _transcode_response(
        self,
        response: StreamingResponse,
        fmt: str,
        max_bit_rate: int | None = None,
    ) -> StreamingResponse:
        """Re-encode an already resolved stream to the format a client asked for.

        Used by OpenSubsonic clients such as Arpeggi that pass `format=mp3|aac`
        plus `maxBitRate` (AVQueuePlayer / CarPlay gapless support).
        """
        codecs = {
            "mp3": ("libmp3lame", "mp3", "audio/mpeg"),
            "aac": ("aac", "adts", "audio/aac"),
            "opus": ("libopus", "ogg", "audio/ogg"),
        }
        codec, muxer, out_type = codecs[fmt]
        bitrate = max(32, min(max_bit_rate or (192 if fmt == "mp3" else 128), 320))
        src_ct = (response.media_type or "").lower()
        in_fmt = None
        if "flac" in src_ct:
            in_fmt = "flac"
        elif "ogg" in src_ct or "opus" in src_ct:
            in_fmt = "ogg"
        elif "mpeg" in src_ct or "mp3" in src_ct:
            in_fmt = "mp3"
        elif "aac" in src_ct or "mp4" in src_ct:
            in_fmt = "aac"
        cmd = ["ffmpeg", "-loglevel", "error"]
        if in_fmt:
            cmd.extend(["-f", in_fmt])
        cmd.extend([
            "-i", "pipe:0", "-vn", "-c:a", codec, "-b:a", f"{bitrate}k",
            "-f", muxer, "pipe:1",
        ])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        async def feed() -> None:
            try:
                async for chunk in response.body_iterator:
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                    await proc.stdin.wait_closed()
                except (OSError, AttributeError):
                    pass
                close = getattr(response.body_iterator, "aclose", None)
                if close is not None:
                    await close()

        feeder = asyncio.create_task(feed())
        try:
            first = await asyncio.wait_for(
                proc.stdout.read(64 * 1024), timeout=_PIPE_START_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            first = b""
        except BaseException:
            await _terminate_proc(proc)
            feeder.cancel()
            await response.close()
            raise
        if not first:
            await _terminate_proc(proc)
            feeder.cancel()
            await response.close()
            raise ValueError("transcode produced no audio")

        async def body() -> AsyncIterator[bytes]:
            try:
                yield first
                while True:
                    chunk = await proc.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                pass
            finally:
                await _terminate_proc(proc)
                feeder.cancel()
                close = getattr(response.body_iterator, "aclose", None)
                if close is not None:
                    await close()

        return StreamingResponse(
            body(),
            status_code=200,
            media_type=out_type,
            headers={"Content-Type": out_type, "Content-Encoding": "identity", "Accept-Ranges": "none"},
        )

    async def _proxy_yt(
        self,
        video_id: str,
        range_header: str | None,
        time_offset: float | None = None,
        fmt: str | None = None,
        recording: PlaybackRecording | None = None,
    ) -> StreamingResponse:
        format_name = fmt or settings.yt_format
        if time_offset and time_offset > 0:
            # The player asked for a server-side seek (it took this for a FLAC stream).
            # Ignoring the offset would play from 0:00 while its clock shows the offset,
            # so cut the YouTube audio here too, as the same restart-at-0 FLAC stream.
            info = await self._ytmusic.stream_info(video_id, fmt=format_name)
            return await self._proxy_ffmpeg(
                info.audio_url,
                info.content_type,
                time_offset=time_offset,
                user_agent=info.http_headers.get("User-Agent"),
            )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                chunks, headers, status = await self._ytmusic.proxy_stream(
                    video_id, range_header=range_header, fmt=format_name, recording=recording
                )
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # A bot check is an IP-level block: no retry or player-client rotation
                # helps, and each attempt costs tens of seconds. Fail fast with a
                # message the player can show instead of spinning forever.
                if _is_bot_check(exc):
                    raise SubsonicError(
                        70,
                        "YouTube đang chặn bot từ máy chủ. Cần file yt_cookies.txt (cookies YouTube đã đăng nhập)."
                    ) from exc
                # yt-dlp's extraction can raise ValueError (timeout, no match) or its
                # own errors after every player-client fallback; httpx can raise
                # transport/status errors. None of them may reach InternalErrorGuard
                # and become a JSON 500 the <audio> element tries to decode as media.
                last_error = exc
                evict = getattr(self._ytmusic, "evict_by_video_id", None)
                if callable(evict):
                    evict(video_id)
                logger.warning(
                    "yt stream attempt %s failed for %s: %r", attempt + 1, video_id, exc
                )
                await asyncio.sleep(0.4 * (attempt + 1))
        else:
            raise SubsonicError(
                70, f"YouTube Music is unavailable right now ({last_error})"
            ) from last_error
        out = {key: headers[key] for key in _STREAM_HEADERS if key in headers}
        out["Content-Encoding"] = "identity"
        return StreamingResponse(
            chunks,
            status_code=status,
            headers=out,
            media_type=headers.get("Content-Type", "application/octet-stream"),
        )

    async def _search(
        self, artist: str, title: str, fmt: str, duration: object
    ) -> Any:
        """Resolve a track to a video id, turning provider failures into a
        deliberate Subsonic error instead of an unhandled exception (500)."""
        try:
            return await self._ytmusic.search(
                artist, title, fmt=fmt, expected_duration_s=duration  # type: ignore[arg-type]
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SubsonicError(70, f"Không tìm được nguồn cho bài này: {exc}") from exc

    # --- public API --------------------------------------------------------

    async def stream(
        self,
        song_id: str,
        range_header: str | None,
        user_id: str | None = None,
        time_offset: float | None = None,
        user_agent: str | None = None,
        format: str | None = None,
        recording: PlaybackRecording | None = None,
        quality_override: str | None = None,
        fast_start: bool = False,
        max_bit_rate: int | None = None,
        require_seekable: bool = False,
        transcode: bool = True,
    ) -> StreamingResponse:
        target = (format or "").lower().strip()
        response = await self._stream_internal(
            song_id, range_header, user_id, time_offset, user_agent, format,
            recording, quality_override, fast_start, require_seekable,
        )
        # transcode=False: the client already accepts the source codec (BitChord's
        # high/low tiers want YouTube opus as-is); re-encoding would burn CPU and
        # emit Accept-Ranges: none, which breaks player seeking.
        if transcode and target in {"mp3", "aac", "opus"}:
            try:
                return await self._transcode_response(response, target, max_bit_rate)
            except Exception as exc:  # noqa: BLE001 - never break playback on a bad transcode
                logger.warning("transcode to %s failed: %s", target, exc)
                return response
        return response

    async def _stream_internal(
        self,
        song_id: str,
        range_header: str | None,
        user_id: str | None = None,
        time_offset: float | None = None,
        user_agent: str | None = None,
        format: str | None = None,
        recording: PlaybackRecording | None = None,
        quality_override: str | None = None,
        fast_start: bool = False,
        require_seekable: bool = False,
    ) -> StreamingResponse:
        effective_fmt = _effective_fmt(format, user_agent)
        yt_kwargs: dict[str, Any] = {}
        if recording is not None:
            yt_kwargs["recording"] = recording
        if time_offset is not None:
            yt_kwargs["time_offset"] = time_offset
        if effective_fmt != settings.yt_format:
            yt_kwargs["fmt"] = effective_fmt

        if song_id.startswith("kr-"):
            raise SubsonicError(70, "Karaoke is not available")
        if song_id.startswith("ytv-"):
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", song_id[4:]):
                raise SubsonicError(70, "Invalid YouTube video id")
            return await self._proxy_yt(song_id, range_header, **yt_kwargs)
        is_yt = song_id.startswith("yt-")
        if not is_yt and not song_id.startswith("st-"):
            raise SubsonicError(70, "Invalid id type")
        quality = (
            quality_override
            or (await db.get_quality(user_id) if user_id else settings.eclipse_quality)
        )
        # Local FLAC cache first (any track except a data-saver YouTube-only pick).
        # A miss fires the background warmer (for st-) and falls through to the
        # add-on / YouTube so playback never waits for the download.
        if quality != db.YT_ONLY_QUALITY and self._cache is not None:
            cached = await self._cache.lookup(song_id)
            if cached is not None:
                if time_offset and time_offset > 0:
                    return await self._proxy_ffmpeg(str(cached.path), "audio/flac", time_offset=time_offset)
                return self._cache.serve(cached, range_header)
            if self._warmer is not None:
                self._warmer.request(song_id)
        meta = await self.song_meta(song_id, user_id)
        if meta is None:
            if is_yt:
                # No metadata means the FLAC bridge cannot be searched; play YouTube.
                return await self._proxy_yt(song_id[3:], range_header, **yt_kwargs)
            raise SubsonicError(70, "Song not found")
        artist = self._artist(meta)
        title = str(meta.get("title") or "")
        duration = meta.get("duration")
        if is_yt:
            # YouTube titles/authors carry video noise, and music videos run longer
            # than the song, so match the provider on cleaned title + artist only.
            flac_artist = _clean_artist(artist)
            flac_title = _clean_youtube_title(title, artist)
            flac_duration = None
        else:
            flac_artist, flac_title, flac_duration = artist, title, duration
        # LOW: data saver, straight to YouTube (yt-dlp) without asking the lossless source.
        if quality == db.YT_ONLY_QUALITY:
            if is_yt:
                return await self._proxy_yt(song_id[3:], range_header, **yt_kwargs)
            info = await self._search(artist, title, effective_fmt, duration)
            return await self._proxy_yt(info.video_id, range_header, **yt_kwargs)

        async def resolve_flac():
            found = await self._flac.resolve(
                artist=flac_artist,
                title=flac_title,
                duration_s=flac_duration,
                quality=quality,
            )
            if not found and is_yt and "," in flac_artist:
                primary_artist = flac_artist.split(",", 1)[0].strip()
                if primary_artist:
                    found = await self._flac.resolve(
                        artist=primary_artist,
                        title=flac_title,
                        duration_s=flac_duration,
                        quality=quality,
                    )
            return found

        flac_task = asyncio.create_task(resolve_flac())
        yt_task: asyncio.Task[Any] | None = None
        flac = None
        flac_wait_s = _FLAC_QUICK_WAIT_S if fast_start else _FLAC_MAX_WAIT_S
        try:
            done, _ = await asyncio.wait({flac_task}, timeout=_FLAC_HEAD_START_S)
            if not done:
                if not is_yt:
                    yt_task = asyncio.create_task(
                        self._search(artist, title, effective_fmt, duration)
                    )
                done, _ = await asyncio.wait(
                    {flac_task}, timeout=max(0.0, flac_wait_s - _FLAC_HEAD_START_S)
                )
            if done:
                flac = flac_task.result()
            else:
                flac_task.cancel()
                logger.warning(
                    "flac_bridge: lookup timed out after %.1fs for %s, falling back to YT",
                    flac_wait_s,
                    song_id,
                )
        except asyncio.CancelledError:
            flac_task.cancel()
            if yt_task is not None:
                yt_task.cancel()
            raise
        except Exception as exc:
            logger.warning("flac_bridge: resolve failed for %s: %s", song_id, exc)

        if flac and flac.is_dash and flac.content_type == "audio/flac" and self._cache is not None:
            self._schedule_dash_cache(song_id, flac.url)

        if require_seekable and flac and flac.is_dash:
            # BitChord/ExoPlayer seek with HTTP Range and disable seeking outright on
            # an ffmpeg-remuxed DASH stream (Accept-Ranges: none). Wait (bounded) for
            # the background DASH->FLAC cache and serve it seekable; if it is not ready
            # in time, drop the FLAC source so the YouTube fallback (which honours
            # Range) plays instead of an unseekable remux.
            cached = await self._await_dash_cache(song_id, _DASH_CACHE_WAIT_S)
            if cached is not None:
                if yt_task is not None:
                    if not yt_task.done():
                        yt_task.cancel()
                    else:
                        yt_task.exception()
                return self._cache.serve(cached, range_header)
            flac = None

        if flac and flac.is_dash and effective_fmt == "m4a":
            if quality.upper() != "HIGH":
                try:
                    high = await self._flac.resolve(
                        artist=flac_artist,
                        title=flac_title,
                        duration_s=flac_duration,
                        quality="HIGH",
                    )
                except Exception as exc:
                    logger.warning("flac_bridge: HIGH fallback failed for %s: %s", song_id, exc)
                    high = None
                flac = high if high and not high.is_dash else None
            else:
                flac = None

        if flac:
            try:
                quality_headers: dict[str, str] = {}
                if flac.bit_depth:
                    quality_headers["X-Audio-Bit-Depth"] = str(flac.bit_depth)
                if flac.sample_rate:
                    quality_headers["X-Audio-Sample-Rate"] = str(flac.sample_rate)
                if flac.is_dash or (time_offset and time_offset > 0):
                    response = await self._proxy_ffmpeg(
                        flac.url, flac.content_type, quality_headers, time_offset=time_offset
                    )
                else:
                    response = await self._proxy_direct(
                        flac.url, range_header, flac.content_type, quality_headers
                    )
                if recording is not None:
                    recording.observe(flac.recording_key)
                if yt_task is not None:
                    if not yt_task.done():
                        yt_task.cancel()
                    else:
                        yt_task.exception()
                return response
            except (httpx.HTTPError, ValueError, SubsonicError, OSError) as exc:
                logger.warning("flac_bridge: proxy failed, falling back to YT: %s", exc)
        if is_yt:
            return await self._proxy_yt(song_id[3:], range_header, **yt_kwargs)
        info = (
            await yt_task
            if yt_task is not None
            else await self._search(artist, title, effective_fmt, duration)
        )
        return await self._proxy_yt(info.video_id, range_header, **yt_kwargs)

    async def download(
        self,
        song_id: str,
        range_header: str | None = None,
        lossless: bool = False,
        user_id: str | None = None,
        user_agent: str | None = None,
        format: str | None = None,
    ) -> StreamingResponse:
        """Download stream: if lossless=True, resolves through FLAC bridge first (TIDAL Hi-Res),
        falling back to yt-dlp. If lossless=False, downloads directly through yt-dlp."""
        effective_fmt = _effective_fmt(format, user_agent)
        yt_kwargs: dict[str, Any] = {}
        if effective_fmt != settings.yt_format:
            yt_kwargs["fmt"] = effective_fmt

        if song_id.startswith("kr-"):
            raise SubsonicError(70, "Karaoke is not available")
        if song_id.startswith("ytv-"):
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", song_id[4:]):
                raise SubsonicError(70, "Invalid YouTube video id")
            resp = await self._proxy_yt(song_id, range_header, **yt_kwargs)
            default_content_type = "audio/mp4" if effective_fmt == "m4a" else "audio/webm"
            content_type = resp.headers.get("Content-Type", default_content_type)
            resp.headers["Content-Disposition"] = _content_disposition("YouTube", song_id[4:], content_type)
            return resp

        is_yt = song_id.startswith("yt-")
        if not is_yt and not song_id.startswith("st-"):
            raise SubsonicError(70, "Invalid id type")

        meta = await self.song_meta(song_id, user_id)
        if meta is None:
            if is_yt:
                video_id = song_id[3:]
                resp = await self._proxy_yt(video_id, range_header, **yt_kwargs)
                default_content_type = "audio/mp4" if effective_fmt == "m4a" else "audio/webm"
                content_type = resp.headers.get("Content-Type", default_content_type)
                resp.headers["Content-Disposition"] = _content_disposition("YouTube", video_id, content_type)
                return resp
            raise SubsonicError(70, "Song not found")

        artist = self._artist(meta)
        title = str(meta.get("title") or "")
        duration = meta.get("duration")

        if lossless:
            quality = (
                await db.get_quality(user_id) if user_id else settings.eclipse_quality
            )
            if is_yt:
                flac_artist = _clean_artist(artist)
                flac_title = _clean_youtube_title(title, artist)
                flac_duration = None
            else:
                flac_artist, flac_title, flac_duration = artist, title, duration
            flac = await self._flac.resolve(
                artist=flac_artist,
                title=flac_title,
                duration_s=flac_duration,
                quality=quality,
            )
            if flac:
                try:
                    disposition = _content_disposition(artist, title, flac.content_type)
                    quality_headers = {"Content-Disposition": disposition}
                    if flac.bit_depth:
                        quality_headers["X-Audio-Bit-Depth"] = str(flac.bit_depth)
                    if flac.sample_rate:
                        quality_headers["X-Audio-Sample-Rate"] = str(flac.sample_rate)
                    if flac.is_dash:
                        return await self._proxy_ffmpeg(
                            flac.url, flac.content_type, quality_headers
                        )
                    return await self._proxy_direct(
                        flac.url, range_header, flac.content_type, quality_headers
                    )
                except (httpx.HTTPError, ValueError, SubsonicError, OSError) as exc:
                    logger.warning("flac_bridge: download proxy failed, falling back to YT: %s", exc)

        # Fallback or standard download: yt-dlp (YouTube Music)
        if is_yt:
            video_id = song_id[3:]
        else:
            info = await self._search(artist, title, effective_fmt, duration)
            video_id = info.video_id

        resp = await self._proxy_yt(video_id, range_header, **yt_kwargs)
        default_content_type = "audio/mp4" if effective_fmt == "m4a" else "audio/webm"
        content_type = resp.headers.get("Content-Type", default_content_type)
        resp.headers["Content-Disposition"] = _content_disposition(artist, title, content_type)
        return resp
