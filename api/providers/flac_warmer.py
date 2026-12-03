"""Background cache warmer driven by a Mornye `--web` instance.

On a cache miss the stream path fires this off and immediately falls back to the
Eclipse add-on / YouTube, so playback never waits for the download. When the
Mornye job finishes, the resulting file is recorded in the cache index and the
next play is served locally.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from config import settings
from providers.flac_cache import FlacCache

logger = logging.getLogger("music")

_APP_PREFIX = "/app/Downloads/"
_POLL_INTERVAL_S = 4.0
_DEADLINE_S = 600.0


class FlacWarmer:
    def __init__(self, http: httpx.AsyncClient, cache: FlacCache) -> None:
        self._http = http
        self._cache = cache
        self._pending: dict[str, asyncio.Task[None]] = {}
        self._sem = asyncio.Semaphore(2)

    @property
    def enabled(self) -> bool:
        return bool(settings.mornye_url)

    def request(self, song_id: str) -> None:
        if not self.enabled or not song_id.startswith("st-") or song_id in self._pending:
            return
        task = asyncio.create_task(self._run(song_id))
        self._pending[song_id] = task
        task.add_done_callback(lambda _t: self._pending.pop(song_id, None))

    async def _run(self, song_id: str) -> None:
        async with self._sem:
            try:
                if await self._cache.lookup(song_id) is not None:
                    return
                base = settings.mornye_url.rstrip("/")
                job_id = await self._enqueue(base, f"https://open.spotify.com/track/{song_id[3:]}")
                if job_id:
                    await self._poll(base, job_id, song_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("flac warmer: %s failed: %s", song_id, exc)

    async def _enqueue(self, base: str, url: str) -> str | None:
        try:
            resp = await self._http.post(
                f"{base}/api/v1/downloads",
                params={"token": settings.mornye_token},
                json={"url": url, "quality": "LOSSLESS"},
                timeout=20,
            )
        except httpx.HTTPError as exc:
            logger.warning("flac warmer: enqueue error: %s", exc)
            return None
        if resp.status_code >= 400:
            logger.warning("flac warmer: enqueue %s %s", resp.status_code, resp.text[:160])
            return None
        return resp.json().get("id")

    async def _poll(self, base: str, job_id: str, song_id: str) -> None:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + _DEADLINE_S
        while loop.time() < deadline:
            await asyncio.sleep(_POLL_INTERVAL_S)
            try:
                resp = await self._http.get(
                    f"{base}/api/v1/downloads/{job_id}",
                    params={"token": settings.mornye_token},
                    timeout=20,
                )
            except httpx.HTTPError:
                continue
            if resp.status_code >= 400:
                return
            data = resp.json()
            status = str(data.get("status") or "")
            if status not in {"done", "completed", "failed", "error"}:
                continue
            if status in {"done", "completed"}:
                rel_path = _result_path(data)
                if rel_path:
                    await self._cache.record(song_id, rel_path)
                    logger.info("flac warmer: cached %s -> %s", song_id, rel_path)
            else:
                logger.warning("flac warmer: job %s for %s ended %s", job_id, song_id, status)
            return


def _result_path(job: dict) -> str | None:
    try:
        for item in job["payload"]["items_detail"]:
            result = item.get("result")
            if result:
                return _relative(str(result))
    except (KeyError, TypeError):
        return None
    return None


def _relative(path: str) -> str:
    if path.startswith(_APP_PREFIX):
        return path[len(_APP_PREFIX):]
    marker = "/Downloads/"
    idx = path.find(marker)
    if idx >= 0:
        return path[idx + len(marker):]
    return path.lstrip("/")
