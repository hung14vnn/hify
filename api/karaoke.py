from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

import httpx
from fastapi.responses import StreamingResponse

from errors import SubsonicError

if TYPE_CHECKING:
    from providers.streaming import StreamService

logger = logging.getLogger("hify.karaoke")

_IDLE_TTL_S = 15 * 60
_VOCAL_CUT_FILTER = (
    "asplit=2[a][b];"
    "[a]lowpass=f=180[bass];"
    "[b]pan=stereo|c0=c0-c1|c1=c1-c0,highpass=f=180,highshelf=f=4200:g=-10[side];"
    "[bass][side]amix=inputs=2:normalize=0:weights='0.9 0.85'"
)


def _has_demucs() -> bool:
    return importlib.util.find_spec("demucs") is not None


def _worker_config() -> tuple[str, Path, Path, str, str] | None:
    url = os.getenv("KARAOKE_WORKER_URL", "").strip().rstrip("/")
    if not url:
        return None
    in_dir = Path(os.getenv("KARAOKE_WORKER_INPUT_DIR", "/karaoke-input"))
    out_dir = Path(os.getenv("KARAOKE_WORKER_OUTPUT_DIR", "/karaoke-cache/karaoke/tmp"))
    in_prefix = os.getenv("KARAOKE_WORKER_INPUT_PREFIX", "/music/.hify-karaoke-tmp").rstrip("/")
    out_prefix = os.getenv("KARAOKE_WORKER_OUTPUT_PREFIX", "/app/cache/karaoke/tmp").rstrip("/")
    return url, in_dir, out_dir, in_prefix, out_prefix


@dataclass
class _KaraokeJob:
    kr_id: str
    song_id: str
    user_id: str
    work_dir: Path
    status: str = "queued"  # queued | processing | ready | failed
    stream_ready: bool = False
    preview: bool = False
    ai_available: bool = False
    error: str | None = None
    audio_path: Path | None = None
    content_type: str = "audio/mp4"
    sessions: set[str] = field(default_factory=set)
    last_access: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None
    meta: dict[str, Any] = field(default_factory=dict)


class KaraokeService:
    """Server-side karaoke generator for streamed tracks (ffmpeg vocal-cut + optional Demucs AI)."""

    def __init__(self, stream_service: StreamService) -> None:
        self._stream = stream_service
        self._root = Path(tempfile.gettempdir()) / "hify-karaoke"
        self._root.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, _KaraokeJob] = {}
        self._sessions: dict[str, str] = {}
        self._worker = _worker_config()
        self._ai_available = bool(self._worker) or _has_demucs()
        self._reaper: asyncio.Task[None] | None = None

    @property
    def ai_available(self) -> bool:
        return self._ai_available

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                now = time.monotonic()
                expired = [
                    kr_id
                    for kr_id, job in self._jobs.items()
                    if (not job.sessions or now - job.last_access > _IDLE_TTL_S)
                    and (job.task is None or job.task.done())
                ]
                for kr_id in expired:
                    self._drop_job(kr_id)
        except asyncio.CancelledError:
            pass

    def _drop_job(self, kr_id: str) -> None:
        job = self._jobs.pop(kr_id, None)
        if not job:
            return
        if job.task and not job.task.done():
            job.task.cancel()
        for sid in list(job.sessions):
            self._sessions.pop(sid, None)
        shutil.rmtree(job.work_dir, ignore_errors=True)

    async def close(self) -> None:
        if self._reaper and not self._reaper.done():
            self._reaper.cancel()
        for kr_id in list(self._jobs):
            self._drop_job(kr_id)

    def _kr_id(self, user_id: str, song_id: str) -> str:
        digest = hashlib.sha256(f"{user_id}:{song_id}".encode("utf-8")).hexdigest()[:16]
        return f"kr-{digest}"

    async def get_karaoke(
        self,
        song_id: str,
        user_id: str,
        *,
        session_id: str | None = None,
        title: str | None = None,
        artist: str | None = None,
        duration: int | None = None,
        cover_art: str | None = None,
    ) -> dict[str, Any]:
        if not song_id or song_id.startswith("kr-"):
            raise SubsonicError(70, "Invalid song id for karaoke")
        self._ensure_reaper()
        kr_id = self._kr_id(user_id, song_id)
        job = self._jobs.get(kr_id)

        if job is None:
            work_dir = self._root / kr_id
            work_dir.mkdir(parents=True, exist_ok=True)
            job = _KaraokeJob(
                kr_id=kr_id,
                song_id=song_id,
                user_id=user_id,
                work_dir=work_dir,
                status="processing",
                ai_available=self._ai_available,
                meta={
                    "id": kr_id,
                    "title": title or "Karaoke",
                    "artist": artist or "",
                    "duration": duration or 0,
                    "coverArt": cover_art,
                },
            )
            self._jobs[kr_id] = job
            job.task = asyncio.create_task(self._run_job(job))
        elif job.status == "failed" and (job.task is None or job.task.done()):
            job.status = "processing"
            job.error = None
            job.task = asyncio.create_task(self._run_job(job))

        sid = session_id if session_id and self._sessions.get(session_id) == kr_id else uuid.uuid4().hex
        job.sessions.add(sid)
        self._sessions[sid] = kr_id
        job.last_access = time.monotonic()

        payload: dict[str, Any] = {
            "sessionId": sid,
            "status": job.status,
            "streamReady": job.stream_ready,
            "preview": job.preview,
            "aiAvailable": job.ai_available,
        }
        if job.error:
            payload["error"] = job.error
        if job.stream_ready:
            payload["song"] = job.meta
        return payload

    def release(self, session_id: str) -> None:
        kr_id = self._sessions.pop(session_id, None)
        if not kr_id:
            return
        job = self._jobs.get(kr_id)
        if not job:
            return
        job.sessions.discard(session_id)
        if not job.sessions:
            self._drop_job(kr_id)

    async def _download_source(self, job: _KaraokeJob) -> Path:
        # Use HIGH (320kbps AAC on TIDAL, same master/timing as LOSSLESS) so download
        # is ~5-10x faster than 50MB+ FLAC before Spleeter decodes to 44.1kHz WAV.
        resp = await self._stream.stream(job.song_id, None, job.user_id, quality_override="HIGH")
        src_path = job.work_dir / "source.bin"
        try:
            with src_path.open("wb") as fh:
                async for chunk in resp.body_iterator:
                    if isinstance(chunk, str):
                        fh.write(chunk.encode("utf-8"))
                    else:
                        fh.write(chunk)
        finally:
            close_fn = getattr(resp.body_iterator, "aclose", None)
            if callable(close_fn):
                await close_fn()
        if not src_path.exists() or src_path.stat().st_size == 0:
            raise RuntimeError("Downloaded audio stream is empty")
        return src_path

    async def _run_ffmpeg_vocal_cut(self, src: Path, dst: Path) -> None:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-vn",
            "-af",
            _VOCAL_CUT_FILTER,
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(dst),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not dst.exists():
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"ffmpeg vocal-cut failed: {detail or proc.returncode}")

    async def _run_demucs(self, src: Path, out_dir: Path) -> Path:
        import sys

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "demucs",
            "--two-stems=vocals",
            "-o",
            str(out_dir),
            str(src),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"demucs failed: {detail or proc.returncode}")
        for wav in out_dir.rglob("no_vocals.wav"):
            m4a = out_dir / "ai_instrumental.m4a"
            enc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(wav),
                "-c:a",
                "aac",
                "-b:a",
                "256k",
                "-movflags",
                "+faststart",
                str(m4a),
            )
            await enc.communicate()
            if enc.returncode == 0 and m4a.exists():
                return m4a
            return wav
        raise RuntimeError("demucs did not produce no_vocals.wav")

    async def _run_worker_ai(self, job: _KaraokeJob, src: Path) -> Path:
        assert self._worker is not None
        url, in_dir, out_dir, in_prefix, out_prefix = self._worker
        job_in_dir = in_dir / job.kr_id
        job_out_dir = out_dir / job.kr_id
        job_in_dir.mkdir(parents=True, exist_ok=True)
        job_out_dir.mkdir(parents=True, exist_ok=True)
        # Worker container runs as non-root user `karaoke`, so make shared dirs/files accessible.
        try:
            in_dir.chmod(0o755)
            job_in_dir.chmod(0o755)
            job_out_dir.chmod(0o777)
        except OSError:
            pass
        worker_src = job_in_dir / "source.bin"
        shutil.copyfile(src, worker_src)
        try:
            worker_src.chmod(0o644)
        except OSError:
            pass
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300.0)) as client:
                resp = await client.post(
                    f"{url}/separate",
                    json={
                        "input_path": f"{in_prefix}/{job.kr_id}/source.bin",
                        "output_dir": f"{out_prefix}/{job.kr_id}",
                    },
                )
            if resp.status_code != 200:
                detail = resp.text[:300]
                raise RuntimeError(f"karaoke-worker HTTP {resp.status_code}: {detail}")
            worker_inst = job_out_dir / "instrumental.m4a"
            if not worker_inst.is_file() or worker_inst.stat().st_size == 0:
                raise RuntimeError("karaoke-worker did not produce instrumental.m4a")
            dst = job.work_dir / "ai_instrumental.m4a"
            shutil.copyfile(worker_inst, dst)
            return dst
        finally:
            shutil.rmtree(job_in_dir, ignore_errors=True)
            shutil.rmtree(job_out_dir, ignore_errors=True)

    async def _run_job(self, job: _KaraokeJob) -> None:
        try:
            src = await self._download_source(job)
            cut_path = job.work_dir / "vocal_cut.m4a"
            await self._run_ffmpeg_vocal_cut(src, cut_path)
            job.audio_path = cut_path
            job.content_type = "audio/mp4"
            job.stream_ready = True
            job.last_access = time.monotonic()

            if self._ai_available:
                job.preview = True
                job.status = "processing"
                try:
                    ai_path = (
                        await self._run_worker_ai(job, src)
                        if self._worker
                        else await self._run_demucs(src, job.work_dir / "demucs")
                    )
                    job.audio_path = ai_path
                    job.content_type = "audio/wav" if ai_path.suffix == ".wav" else "audio/mp4"
                    job.preview = False
                    job.status = "ready"
                except Exception as exc:
                    logger.warning("karaoke AI stem failed for %s: %s", job.song_id, exc)
                    job.error = str(exc)
                    job.status = "failed"
            else:
                job.preview = False
                job.status = "ready"

            # Source file is no longer needed once stems/cut are written.
            try:
                os.remove(src)
            except OSError:
                pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("karaoke job failed for %s: %s", job.song_id, exc)
            job.status = "failed"
            job.error = str(exc)

    async def stream_karaoke(self, kr_id: str, range_header: str | None) -> StreamingResponse:
        job = self._jobs.get(kr_id)
        if not job or not job.stream_ready or not job.audio_path or not job.audio_path.exists():
            raise SubsonicError(70, "Karaoke stream is not ready")
        job.last_access = time.monotonic()
        path = job.audio_path
        total = path.stat().st_size
        start = 0
        end = total - 1
        status = 200
        headers: dict[str, str] = {
            "Content-Type": job.content_type,
            "Accept-Ranges": "bytes",
            "Content-Encoding": "identity",
            "Cache-Control": "no-store",
        }
        if range_header:
            m = re.match(r"^bytes=(\d+)-(\d+)?$", range_header.strip())
            if m:
                start = min(int(m.group(1)), max(0, total - 1))
                end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
                if end >= start:
                    status = 206
                    headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        length = max(0, end - start + 1)
        headers["Content-Length"] = str(length)

        async def body() -> AsyncIterator[bytes]:
            remaining = length
            with path.open("rb") as fh:
                fh.seek(start)
                while remaining > 0:
                    chunk = fh.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(body(), status_code=status, headers=headers, media_type=job.content_type)
