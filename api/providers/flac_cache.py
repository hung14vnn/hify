"""Local FLAC file cache: served before the add-on / YouTube fallbacks.

Files are written by a background warmer (Mornye) into the same directory the
api container mounts; this class only reads/serves them, reports the real
sample rate / bit depth, and enforces the size cap.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from fastapi.responses import StreamingResponse

import db
from config import settings

logger = logging.getLogger("music")

_CHUNK = 256 * 1024

_META_CACHE: dict[str, tuple[int, float, bytes]] = {}


def flac_metadata_prefix(path: Path) -> bytes:
    """The file's fLaC magic plus every metadata block, up to and including LAST.

    Mid-file byte ranges of a FLAC file carry no fLaC magic or STREAMINFO, so
    decoders that must initialise from the stream start (Chromium's FLAC
    demuxer in BitChord's desktop player, raw ffmpeg) fail on them and the
    seek silently reverts. Serving the metadata in front of an offset range
    lets those clients parse the header, discard the partial first frame and
    resync on the next frame boundary. Parsed once per file, cached by
    (size, mtime).
    """
    key = str(path)
    try:
        stat = path.stat()
    except OSError:
        return b""
    hit = _META_CACHE.get(key)
    if hit is not None and hit[0] == stat.st_size and hit[1] == stat.st_mtime:
        return hit[2]
    prefix = b""
    try:
        with open(path, "rb") as fh:
            if fh.read(4) != b"fLaC":
                return b""
            prefix = b"fLaC"
            while True:
                hdr = fh.read(4)
                if len(hdr) < 4:
                    return b""
                length = int.from_bytes(hdr[1:], "big")
                block = fh.read(length)
                if len(block) < length:  # truncated file
                    return b""
                prefix += hdr + block
                if hdr[0] & 0x80:  # LAST block
                    break
    except OSError:
        return b""
    _META_CACHE[key] = (stat.st_size, stat.st_mtime, prefix)
    return prefix


@dataclass(slots=True)
class CachedFile:
    path: Path
    sample_rate: int | None
    bit_depth: int | None


def _probe(path: Path) -> tuple[int | None, int | None]:
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=sample_rate,bits_per_raw_sample,bits_per_sample",
                "-of", "default=nw=1:nk=1", str(path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
        ).stdout.decode()
    except (subprocess.SubprocessError, OSError):
        return None, None
    sample_rate = bit_depth = None
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if lines and lines[0].isdigit():
        sample_rate = int(lines[0])
    for candidate in lines[1:3]:
        if candidate.isdigit() and int(candidate) > 0:
            bit_depth = int(candidate)
            break
    return sample_rate, bit_depth


class FlacCache:
    def __init__(self) -> None:
        self.dir = Path(settings.flac_cache_dir)
        self.max_bytes = int(settings.flac_cache_max_gb * 1024**3)

    async def lookup(self, track_key: str) -> CachedFile | None:
        row = await db.get_flac_file(track_key)
        if row is None:
            return None
        path = self.dir / row[0]
        if not path.is_file():
            await db.delete_flac_file(track_key)
            return None
        await db.touch_flac_file(track_key)
        return CachedFile(path, row[2], row[3])

    async def record(self, track_key: str, rel_path: str) -> None:
        path = self.dir / rel_path
        try:
            size = path.stat().st_size
        except OSError:
            return
        sample_rate, bit_depth = await asyncio.to_thread(_probe, path)
        await db.save_flac_file(track_key, rel_path, size, sample_rate, bit_depth)

    def serve(self, cached: CachedFile, range_header: str | None) -> StreamingResponse:
        path = cached.path
        total = path.stat().st_size
        headers = {
            "Content-Type": "audio/flac",
            "Content-Encoding": "identity",
            "Accept-Ranges": "bytes",
        }
        if cached.sample_rate:
            headers["X-Audio-Sample-Rate"] = str(cached.sample_rate)
        if cached.bit_depth:
            headers["X-Audio-Bit-Depth"] = str(cached.bit_depth)
        start, end = 0, total - 1
        status = 200
        match = re.match(r"^bytes=(\d+)-(\d*)$", (range_header or "").strip())
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else total - 1
            if end >= total:
                end = total - 1
            if start >= total or start > end:
                return StreamingResponse(
                    iter(()),
                    status_code=416,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        length = end - start + 1
        # A mid-file FLAC range is undecodable on its own: no fLaC magic or
        # STREAMINFO precedes the frames, so Chromium-based players (BitChord
        # desktop) and raw ffmpeg fail to initialise and the seek silently
        # reverts. Prepend the file's metadata blocks; the client discards the
        # partial first frame and resyncs on the next frame boundary.
        # Content-Range still describes the requested range; Content-Length
        # covers prefix + slice.
        prefix = b""
        if start > 0:
            prefix = flac_metadata_prefix(path)
            if start < len(prefix):
                prefix = b""  # range starts inside the metadata; do not duplicate
        headers["Content-Length"] = str(len(prefix) + length)

        def body():
            if prefix:
                yield prefix
            with open(path, "rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(_CHUNK, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(body(), status_code=status, headers=headers, media_type="audio/flac")

    async def evict(self) -> None:
        if self.max_bytes <= 0:
            return
        rows = await db.flac_cache_rows()
        total = sum(row[2] for row in rows)
        if total <= self.max_bytes:
            return
        rows.sort(key=lambda row: row[3])
        removed = 0
        for key, rel_path, size, _ in rows:
            if total <= self.max_bytes:
                break
            try:
                (self.dir / rel_path).unlink(missing_ok=True)
            except OSError:
                pass
            await db.delete_flac_file(key)
            total -= size
            removed += 1
        if removed:
            logger.info("flac cache: evicted %d file(s), now %d MB", removed, total // (1024 * 1024))

    async def janitor(self) -> None:
        while True:
            try:
                await asyncio.sleep(300)
                await self.evict()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("flac cache janitor: %s", exc)
