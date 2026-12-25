"""SEEKTABLE splicing for cached FLAC files.

Chromium's FFmpegDemuxer (BitChord desktop) and Windows MFFlacSource (WASAPI
exclusive) seek FLAC by byte offset. Without a SEEKTABLE, ffmpeg's flacdec
guesses a mid-frame position and the decode dies — BitChord desktop reports
PIPELINE_ERROR_READ and snaps back to 0:00. This module enumerates frames with
ffprobe (frame pts = first sample number in the 1/sample_rate time base,
pkt_pos = byte offset) and splices a spec-shaped SEEKTABLE in right after
STREAMINFO. Audio bytes are untouched (no re-encode); comments/artwork/padding
are preserved; the file is rewritten atomically and validated afterwards.

The block lands before the frames, so every stored offset shifts by exactly
the block's own size (4 header bytes + 9 bytes per point: a 32-bit sample
number plus a 40-bit byte offset).
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger("music")

SEEKTABLE_TYPE = 3
MAX_POINTS = 65535
_POINT_SIZE = 9  # 32-bit first sample + 40-bit byte offset


def parse_blocks(data: bytes) -> tuple[list[tuple[int, bool, bytes]], int]:
    """Return [(btype, last, body), ...] and the offset where frames start."""
    if data[:4] != b"fLaC":
        raise ValueError("not a FLAC file")
    blocks: list[tuple[int, bool, bytes]] = []
    off = 4
    while True:
        if off + 4 > len(data):
            raise ValueError("truncated metadata")
        btype = data[off] & 0x7F
        last = bool(data[off] & 0x80)
        length = int.from_bytes(data[off + 1:off + 4], "big")
        body = data[off + 4:off + 4 + length]
        if len(body) != length:
            raise ValueError("truncated block body")
        blocks.append((btype, last, body))
        off += 4 + length
        if last:
            return blocks, off


def ffprobe_frames(path: Path) -> list[tuple[int, int]]:
    """[(first_sample, byte_offset), ...] in decode order."""
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "frame=pts,pkt_pos", "-of", "csv=p=0", str(path),
        ],
        capture_output=True, text=True, timeout=600, check=True,
    ).stdout
    entries: list[tuple[int, int]] = []
    seen: set[int] = set()
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            pts, pos = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if pts < 0 or pos <= 0 or pts in seen:
            continue
        seen.add(pts)
        entries.append((pts, pos))
    entries.sort()
    return entries


def _validate(path: Path, entries: list[tuple[int, int]]) -> None:
    """Re-read the written file: seektable present, offsets land on frame syncs."""
    data = path.read_bytes()
    blocks, frames_off = parse_blocks(data)
    tables = [b for t, _l, b in blocks if t == SEEKTABLE_TYPE]
    if len(tables) != 1:
        raise ValueError(f"expected exactly one SEEKTABLE, got {len(tables)}")
    body = tables[0]
    if len(body) % _POINT_SIZE or not body or len(body) // _POINT_SIZE > len(entries):
        raise ValueError("seektable size mismatch")
    step = max(1, (len(body) // _POINT_SIZE) // 5)
    with open(path, "rb") as fh:
        for i in range(0, len(body) - (_POINT_SIZE - 1), step * _POINT_SIZE):
            offset = int.from_bytes(body[i + 4:i + 9], "big")
            if offset >= len(data):
                raise ValueError(f"seektable offset {offset} beyond EOF")
            fh.seek(offset)
            two = fh.read(2)
            if len(two) != 2 or two[0] != 0xFF or not (0xF8 <= two[1] <= 0xFF):
                raise ValueError(f"offset {offset} is not a frame sync: {two.hex()}")
    if data[frames_off] != 0xFF:
        raise ValueError("frames do not start at a sync code")


def ensure_seektable(path: Path, keep_bak: bool = False) -> str:
    """Splice a SEEKTABLE into *path* when it lacks one; returns a status string.

    Raises on unreadable/corrupt files or ffprobe failures; the original stays
    untouched unless the rewritten file passes validation.
    """
    original = path.read_bytes()
    blocks, frames_off = parse_blocks(original)
    if any(btype == SEEKTABLE_TYPE for btype, _last, _body in blocks):
        return "already has a SEEKTABLE"
    if not blocks or blocks[0][0] != 0:
        return "no STREAMINFO; skipped"
    entries = ffprobe_frames(path)[:MAX_POINTS]
    if len(entries) < 2:
        return "ffprobe found too few frames; skipped"
    # The block is inserted before the frames, so every frame byte offset
    # shifts by exactly the block's own size (4 header + 9 bytes per point).
    shift = 4 + _POINT_SIZE * len(entries)
    entries = [(sample, offset + shift) for sample, offset in entries]
    table = b"".join(
        sample.to_bytes(4, "big") + offset.to_bytes(5, "big") for sample, offset in entries
    )
    block = bytes([SEEKTABLE_TYPE]) + len(table).to_bytes(3, "big") + table

    out = bytearray(b"fLaC")
    rebuilt: list[bytes] = []
    for i, (btype, _last, body) in enumerate(blocks):
        raw = bytearray(bytes([btype]) + len(body).to_bytes(3, "big") + body)
        raw[0] &= 0x7F  # clear LAST; re-set below
        rebuilt.append(bytes(raw))
        if i == 0:  # SEEKTABLE goes right after STREAMINFO
            rebuilt.append(block)
    last_block = bytearray(rebuilt[-1])
    last_block[0] |= 0x80
    rebuilt[-1] = bytes(last_block)
    for chunk in rebuilt:
        out += chunk
    out += original[frames_off:]

    if keep_bak:
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp.flac")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(out)
        _validate(tmp, entries)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return f"seektable added: {len(entries)} points, +{len(block)} bytes"
