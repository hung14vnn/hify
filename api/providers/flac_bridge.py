"""FLAC playback through Eclipse Music add-ons (the Stream-Bridge approach).

Each add-on is a personal HTTPS manifest URL; its root exposes
``manifest.json``, ``resolve-isrc``, ``resolve``, ``search`` and
``stream/<id>``. Only direct audio URLs are accepted here: HLS/DASH
responses are rejected because the player is a plain <audio> element.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

import httpx

import db
from config import settings
from providers import start_lookup
from providers.eclipse_auth import EclipseAuth

logger = logging.getLogger("music")

_MANIFEST_TTL = 10 * 60.0
_MANIFEST_ERROR_TTL = 10.0
_RESOLVE_TTL = 30 * 60.0
# A track the add-ons *answered* "not here" for: replaying it must not pay the
# lookup (and the player's 8 s cap) again. Catalogs rarely backfill, so both the
# memory entry and the DB copy (restart-safe) live 30 days before a retry.
_MISS_TTL = 30 * 86400.0
_MISS_DB_TTL_S = 30 * 86400
_MISS_KEY_PREFIX = "miss:"
# Signed stream URLs from the add-on live ~1h. 30 min is the fallback when the
# response has no `expiresAt`; when it does, we trust it (minus the buffer below)
# so a replay inside the hour skips the slow /stream/<id> round trip (~2 s here).
_URL_TTL = 30 * 60.0
_URL_EXPIRY_BUFFER_S = 5 * 60.0
# A rejected bearer token stays rejected for a minute: no point hammering the
# token endpoint (and filling the log) on every track while it needs renewal.
_TOKEN_FAILURE_TTL = 60.0

_TrackKey = tuple[str, str, float | None, str | None, str]


class _AddonUnreachable(Exception):
    """The add-on failed to answer; not evidence that the track is missing."""


@dataclass(slots=True)
class FlacStream:
    url: str
    content_type: str
    duration_s: float | None
    provider: str
    bit_depth: int | None = None
    sample_rate: int | None = None
    is_dash: bool = False
    recording_key: str | None = None


def _clean_track_title(title: str) -> str:
    # remove trailing noise like (Remastered...), [Explicit], (Single Version), etc.
    t = re.sub(
        r"\s*[\(\[](?:remastered|explicit|single|deluxe|bonus|anniversary|feat\.?|radio edit)[^\)\]]*[\)\]]",
        "",
        title,
        flags=re.I,
    )
    return t.strip()


def _norm(value: Any) -> str:
    text = str(value or "").lower().replace("&", " and ")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _content_type(codec: str, fmt: str, container: str, url: str) -> str | None:
    values = {codec, fmt, container}
    if values & {"flac", "audio/flac", "audio/x-flac"} or re.search(
        r"\.flac(?:[?#]|$)", url, re.I
    ):
        return "audio/flac"
    if values & {"m4a", "mp4", "alac", "audio/mp4"}:
        return "audio/mp4"
    if values & {"aac", "audio/aac"}:
        return "audio/aac"
    if values & {"mp3", "mpeg", "audio/mpeg"} or re.search(
        r"\.mp3(?:[?#]|$)", url, re.I
    ):
        return "audio/mpeg"
    if values & {"opus", "ogg", "vorbis", "audio/ogg"} or re.search(
        r"\.(?:opus|ogg)(?:[?#]|$)", url, re.I
    ):
        return "audio/ogg"
    return None


def _base(raw: str) -> str:
    value = raw.strip().rstrip("/")
    if value.lower().endswith("/manifest.json"):
        value = value[: -len("/manifest.json")]
    return value


class FlacBridge:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._http = client
        self._auth = EclipseAuth(client, settings)
        self._addons = tuple(_base(item) for item in settings.eclipse_addons)
        self._manifests: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._resolved: dict[_TrackKey, tuple[float, str, str]] = {}
        self._missed: dict[_TrackKey, float] = {}
        self._urls: dict[str, tuple[float, FlacStream]] = {}
        self._access_tokens: dict[str, tuple[float, str]] = {}
        self._token_failures: dict[str, float] = {}
        self._pending_manifests: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
        self._pending_tokens: dict[str, asyncio.Task[str | None]] = {}
        self._pending_tracks: dict[_TrackKey, asyncio.Task[FlacStream | None]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._addons)

    async def _get_access_token(self, addon_id: str | None) -> str | None:
        if not addon_id:
            return None
        cached = self._access_tokens.get(addon_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        failed = self._token_failures.get(addon_id)
        if failed and failed > time.monotonic():
            return None
        if not await self._auth.token():
            return None
        task = self._pending_tokens.get(addon_id)
        if task is None:
            task = start_lookup(self._pending_tokens, addon_id, self._request_token(addon_id))
        return await asyncio.shield(task)

    async def _request_token(self, addon_id: str) -> str | None:
        token_timeout = min(settings.eclipse_timeout_s, 5.0)
        force_bearer = False
        for attempt in range(3):
            now = time.monotonic()
            bearer = await self._auth.token(force=force_bearer)
            force_bearer = False
            if not bearer:
                self._token_failures[addon_id] = now + _TOKEN_FAILURE_TTL
                return None
            try:
                resp = await self._http.post(
                    "https://api.eclipsemusic.app/api/addon-access/token",
                    params={"addon": addon_id},
                    headers={"Authorization": f"Bearer {bearer}"},
                    timeout=token_timeout,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    token = data.get("token")
                    expires_in = float(data.get("expiresIn") or 300)
                    ttl = max(60.0, expires_in - 30.0)
                    self._access_tokens[addon_id] = (now + ttl, token)
                    self._token_failures.pop(addon_id, None)
                    return token
                self._token_failures[addon_id] = now + _TOKEN_FAILURE_TTL
                if resp.status_code == 401 and self._auth.can_renew and attempt == 0:
                    # The session may have been revoked before its exp claim; re-login once.
                    force_bearer = True
                    continue
                if resp.status_code == 401:
                    logger.warning(
                        "Eclipse access token rejected (401): renew ECLIPSE_BEARER_TOKEN in .env — %s",
                        resp.text.strip(),
                    )
                else:
                    logger.warning("Failed to fetch Eclipse access token: %s %s", resp.status_code, resp.text)
                return None
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt == 0:
                    continue
                logger.warning("Failed to fetch Eclipse access token: %s", exc or type(exc).__name__)
            except Exception as exc:
                logger.warning("Failed to fetch Eclipse access token: %s", exc or type(exc).__name__)
                return None
        return None

    async def _json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        addon_id: str | None = None,
    ) -> dict[str, Any] | None:
        """JSON from the add-on (None: answered with no usable data); raises ``_AddonUnreachable`` when silent."""
        needs_token = bool(addon_id and self._auth.current())
        for attempt in range(2 if needs_token else 1):
            headers = {}
            if needs_token and addon_id:
                token = await self._get_access_token(addon_id)
                if not token:
                    raise _AddonUnreachable(f"no access token for {addon_id}")
                headers["X-Eclipse-Access"] = token
            try:
                response = await self._http.get(
                    url, params=params, headers=headers if headers else None, timeout=settings.eclipse_timeout_s
                )
                if response.status_code in (401, 403) and needs_token and addon_id and attempt == 0:
                    self._access_tokens.pop(addon_id, None)
                    self._token_failures.pop(addon_id, None)
                    await self._auth.token(force=True)
                    continue
                if response.status_code >= 500 or response.status_code in (401, 403, 408, 429):
                    raise _AddonUnreachable(f"{response.status_code} from {url}")
                if response.status_code >= 400:
                    return None
                data = response.json()
                return data if isinstance(data, dict) else None
            except (httpx.HTTPError, ValueError) as exc:
                raise _AddonUnreachable(f"{type(exc).__name__} from {url}") from exc
        return None

    async def warm_manifests(self) -> None:
        """Prefetch manifests and access tokens for configured add-ons in background.

        The access token is required by every add-on call and costs a round trip
        on a cold start; grabbing it here removes that latency from the first play.
        """
        for base in self._addons:
            try:
                m = await self._manifest(base)
                if m:
                    logger.info("flac_bridge: warmed manifest for %s (id=%s)", base, m.get("id"))
                    await self._get_access_token(m.get("id"))
            except Exception as exc:
                logger.warning("flac_bridge: warm manifest failed for %s: %s", base, exc)

    async def _manifest(self, base: str) -> dict[str, Any] | None:
        cached = self._manifests.get(base)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        task = self._pending_manifests.get(base)
        if task is None:
            task = start_lookup(self._pending_manifests, base, self._request_manifest(base))
        return await asyncio.shield(task)

    async def _request_manifest(self, base: str) -> dict[str, Any] | None:
        now = time.monotonic()
        try:
            data = await self._json(base + "/manifest.json")
        except _AddonUnreachable:
            data = None
        if data is not None and isinstance(data.get("resources"), list):
            resources = {str(item) for item in data["resources"]}
            data = {**data, "resources": resources}
            self._manifests[base] = (now + _MANIFEST_TTL, data)
            return data
        # Never cache failure for 10 minutes; retry quickly on failure
        self._manifests[base] = (now + _MANIFEST_ERROR_TTL, None)
        return None

    @staticmethod
    def _match(
        title: str, artist: str, duration_s: float | None, item: dict[str, Any]
    ) -> bool:
        item_title = _norm(item.get("title") or item.get("name"))
        req_title = _norm(title)
        if item_title != req_title:
            clean_item = _norm(_clean_track_title(item.get("title") or item.get("name") or ""))
            clean_req = _norm(_clean_track_title(title))
            if clean_item != clean_req and not (clean_req and (clean_req in clean_item or clean_item in clean_req)):
                return False

        candidate_artists = item.get("artists")
        if isinstance(candidate_artists, list) and candidate_artists:
            names = [
                _norm(entry.get("name") if isinstance(entry, dict) else entry)
                for entry in candidate_artists
            ]
        else:
            names = [_norm(item.get("artist"))]
        norm_art = _norm(artist)
        if norm_art not in names and not any((norm_art in name or (name and name in norm_art)) for name in names if name):
            return False

        candidate_duration = item.get("durationMs")
        if candidate_duration is None and item.get("duration") is not None:
            try:
                candidate_duration = float(item["duration"]) * 1000
            except (TypeError, ValueError):
                candidate_duration = None
        if duration_s and candidate_duration:
            try:
                if abs(float(candidate_duration) / 1000 - duration_s) > settings.eclipse_duration_tolerance_s:
                    return False
            except (TypeError, ValueError):
                pass
        return True

    async def _track_id(
        self, base: str, manifest: dict[str, Any], artist: str, title: str, duration_s: float | None
    ) -> str | None:
        addon_id = manifest.get("id")
        resources: set[str] = manifest.get("resources") or set()
        if "resolve" in resources:
            params = {"title": title, "artist": artist}
            if duration_s:
                params["durationMs"] = int(duration_s * 1000)
            data = await self._json(base + "/resolve", params, addon_id=addon_id)
            if data:
                item = data.get("item") or data.get("track") or data.get("result")
                if isinstance(item, dict) and item.get("id") and self._match(title, artist, duration_s, item):
                    return str(item["id"])
                if isinstance(data.get("result"), dict) and data["result"].get("item"):
                    item = data["result"]["item"]
                    if isinstance(item, dict) and item.get("id") and self._match(title, artist, duration_s, item):
                        return str(item["id"])
        if "search" in resources:
            data = await self._json(base + "/search", {"q": f"{artist} {title}"}, addon_id=addon_id)
            tracks = data.get("tracks") if data else None
            if isinstance(tracks, list):
                for item in tracks:
                    if isinstance(item, dict) and item.get("id") and self._match(title, artist, duration_s, item):
                        return str(item["id"])
        return None

    @staticmethod
    def _unwrap(payload: dict[str, Any]) -> dict[str, Any]:
        current: dict[str, Any] = payload
        for _ in range(3):
            if any(key in current for key in ("url", "streamURL", "streamUrl")):
                return current
            for key in ("data", "stream", "result"):
                nested = current.get(key)
                if isinstance(nested, dict):
                    current = nested
                    break
            else:
                return current
        return current

    async def _stream_url(
        self, base: str, track_id: str, quality: str, addon_id: str | None = None
    ) -> FlacStream | None:
        key = f"{base}|{track_id}|{quality}"
        now = time.monotonic()
        cached = self._urls.get(key)
        if cached and cached[0] > now:
            return cached[1]
        data = await self._json(f"{base}/stream/{track_id}", {"quality": quality}, addon_id=addon_id)
        if not data:
            return None
        stream = self._unwrap(data)
        url = str(stream.get("url") or stream.get("streamURL") or stream.get("streamUrl") or "")
        if not re.match(r"^https?://", url, re.I):
            return None

        is_dash = bool(
            re.search(r"\.(m3u8|mpd)(?:[?#]|$)", url, re.I)
            or str(stream.get("manifest") or "").lower() in {"dash", "hls"}
        )
        if not is_dash:
            if stream.get("manifest") and str(stream.get("manifest")).lower() != "none":
                return None

        codec = str(stream.get("codec") or "").lower()
        fmt = str(stream.get("format") or "").lower()
        container = str(stream.get("container") or "").lower()
        content_type = _content_type(codec, fmt, container, url)
        if content_type is None:
            if is_dash and ("flac" in fmt or "flac" in codec or "flac" in container):
                content_type = "audio/flac"
            else:
                return None
        lossless = content_type == "audio/flac"
        if quality.upper() in {"HI_RES_LOSSLESS", "LOSSLESS"} and not lossless:
            return None
        duration = stream.get("duration")
        expires = time.monotonic() + _URL_TTL
        expiry = stream.get("expiresAt")
        if expiry:
            try:
                expiry_s = float(expiry)
                if expiry_s < 1e12:
                    expiry_s *= 1000
                remaining = (expiry_s - time.time() * 1000) / 1000
                # Trust the add-on's expiry (the old min() with a 10 min default
                # threw away ~50 min of useful cache on every signed URL).
                expires = time.monotonic() + max(remaining - _URL_EXPIRY_BUFFER_S, 0)
            except (TypeError, ValueError):
                pass
        bit_depth = int(stream["bitDepth"]) if stream.get("bitDepth") else None
        sample_rate = int(stream["sampleRate"]) if stream.get("sampleRate") else None
        if lossless:
            # Tidal CD lossless is 16-bit / 44.1 kHz; the add-on often omits these
            # fields, which made the player fall back to the engine rate (48 kHz).
            if bit_depth is None:
                bit_depth = 16
            if sample_rate is None and quality.upper() != "HI_RES_LOSSLESS":
                sample_rate = 44100
        result = FlacStream(
            url=url,
            content_type=content_type,
            duration_s=float(duration) if duration else None,
            provider=base,
            bit_depth=bit_depth,
            sample_rate=sample_rate,
            is_dash=is_dash,
            recording_key="flac:" + hashlib.sha256(f"{base}\0{track_id}".encode()).hexdigest(),
        )
        self._urls[key] = (expires, result)
        logger.info(
            "flac_bridge: %s (dash=%s) for %s via %s (%s)",
            content_type,
            is_dash,
            track_id,
            base,
            quality,
        )
        return result

    def _is_missed(self, key: _TrackKey) -> bool:
        expires = self._missed.get(key)
        if expires is None:
            return False
        if expires > time.monotonic():
            return True
        del self._missed[key]
        return False

    async def resolve(
        self,
        *,
        artist: str,
        title: str,
        duration_s: float | None = None,
        isrc: str | None = None,
        quality: str | None = None,
    ) -> FlacStream | None:
        if not self.enabled or not artist or not title:
            return None
        effective = (quality or settings.eclipse_quality).upper()
        key = (artist, title, duration_s, isrc, effective)
        if self._is_missed(key):
            return None
        task = self._pending_tracks.get(key)
        if task is None:
            task = start_lookup(self._pending_tracks, key, self._resolve_track(key))
        # Cancelling a two-byte probe must not cancel the player's lookup.
        return await asyncio.shield(task)

    async def _resolve_track(self, key: _TrackKey) -> FlacStream | None:
        artist, title, duration_s, isrc, effective = key
        if self._is_missed(key):
            return None
        now = time.monotonic()
        cached = self._resolved.get(key)
        db_key = f"flac:{_norm(artist)}|{_norm(title)}|{int(duration_s) if duration_s else ''}"
        db_cached = None
        if not (cached and cached[0] > now):
            db_cached = await db.get_stream_resolve(db_key)
            if db_cached is None and await db.get_stream_resolve(
                _MISS_KEY_PREFIX + db_key, _MISS_DB_TTL_S
            ):
                self._missed[key] = now + _MISS_TTL
                return None
        # Only a "no such track" answer from every add-on may be remembered as a
        # miss; an add-on that is down or failed to stream proves nothing.
        conclusive = True
        for base in self._addons:
            try:
                manifest = await self._manifest(base)
                if manifest is None:
                    conclusive = False
                    continue
                addon_id = manifest.get("id")
                if cached and cached[0] > now and cached[1] == base:
                    stream = await self._stream_url(base, cached[2], effective, addon_id=addon_id)
                    if stream:
                        return stream
                    # The add-on knew this track before; a dead URL proves nothing.
                    conclusive = False
                elif db_cached and db_cached[0] == base:
                    stream = await self._stream_url(base, db_cached[1], effective, addon_id=addon_id)
                    if stream:
                        self._resolved[key] = (now + _RESOLVE_TTL, base, db_cached[1])
                        return stream
                    conclusive = False
                track_id = None
                resources: set[str] = manifest.get("resources") or set()
                if isrc and "isrc" in resources:
                    data = await self._json(base + "/resolve-isrc", {"isrc": isrc}, addon_id=addon_id)
                    if data and data.get("trackId"):
                        track_id = str(data["trackId"])
                if not track_id:
                    track_id = await self._track_id(base, manifest, artist, title, duration_s)
                if not track_id:
                    continue
                stream = await self._stream_url(base, track_id, effective, addon_id=addon_id)
                if stream:
                    self._resolved[key] = (now + _RESOLVE_TTL, base, track_id)
                    await db.save_stream_resolve(db_key, base, track_id)
                    return stream
                conclusive = False
            except _AddonUnreachable as exc:
                logger.info("flac_bridge: add-on %s unreachable: %s", base, exc)
                conclusive = False
        if conclusive:
            self._missed[key] = time.monotonic() + _MISS_TTL
            await db.save_stream_resolve(_MISS_KEY_PREFIX + db_key, "-", "")
        return None
