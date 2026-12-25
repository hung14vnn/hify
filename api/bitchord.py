"""BitChord addon bridge.

BitChord (Android YouTube-Music client) loads third-party sources over a tiny
HTTP contract documented at https://bitchord.kushagrasingh.in/docs:

* ``GET /manifest.json``  - addon identity + quality options (public).
* ``GET /search?q=...``   - ``{"tracks": [...]}``, live catalogue lookup.
* ``GET /stream/{id}``    - ``{"url": <absolute media url>, codec, ...}``.

Unlike the Subsonic gateway this is a *search* service: BitChord calls these
per query, so hify's Spotify + YouTube Music search and FLAC/Opus streaming map
directly onto it. Routes live under ``/bitchord`` and never require a hify
login; an optional ``BITCHORD_ADDON_SECRET`` path segment plus short-lived
signed media URLs keep the endpoint private.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from config import settings
from errors import SubsonicError
from models import song_from_spotify, song_from_yt

logger = logging.getLogger(__name__)
router = APIRouter()

ADDON_ID = "ninja.hungtp.hify"
ADDON_NAME = "hify"
ADDON_VERSION = "1.0.0"
_MEDIA_TTL_S = 7200  # signed media URLs live 2h; private addon, avoids 403 on resume/seek

_MANIFEST = {
    "id": ADDON_ID,
    "name": ADDON_NAME,
    "version": ADDON_VERSION,
    "resources": ["search", "stream"],
    "allowDownloads": 1,
    "settings": [
        {
            "key": "quality",
            "type": "select",
            "label": "Audio quality",
            "default": "lossless",
            # Best option first: BitChord sends the first one until a pick.
            "options": [
                {"value": "lossless", "label": "Lossless (FLAC)"},
                {"value": "high", "label": "High (YouTube)"},
                {"value": "low", "label": "Low (data saver)"},
            ],
        }
    ],
}


def _services(request: Request) -> dict[str, Any]:
    return request.app.state.services


def _secret_prefix() -> str:
    return f"/bitchord/{settings.bitchord_secret}" if settings.bitchord_secret else "/bitchord"


def _public_base(request: Request) -> str:
    return settings.public_base_url or str(request.base_url).rstrip("/")


# --- media URL signing -------------------------------------------------------


def _media_secret() -> bytes:
    return (settings.bitchord_secret or settings.subsonic_secret or "hify-bitchord").encode("utf-8")


def _sign(track_id: str, exp: int) -> str:
    message = f"{track_id}.{exp}".encode("utf-8")
    return hmac.new(_media_secret(), message, hashlib.sha256).hexdigest()[:32]


def _media_allowed(track_id: str, exp: str | None, sig: str | None) -> bool:
    if not exp or not sig:
        return False
    try:
        if int(exp) < time.time():
            return False
    except ValueError:
        return False
    return hmac.compare_digest(_sign(track_id, int(exp)), sig)


# --- quality mapping ---------------------------------------------------------


def _quality_map(quality: str | None) -> tuple[str | None, str | None]:
    """BitChord quality tier -> (stream quality_override, YouTube format).

    The lossless tier pins LOSSLESS (not the server default). A DASH lossless
    manifest cannot be Range-seeked, so the media route asks the streamer for a
    seekable source (``require_seekable``): it serves the local FLAC cache once
    the background DASH download lands, and falls back to YouTube when it is not
    ready, rather than an unseekable remux.
    """
    tier = (quality or "").strip().lower()
    if tier == "high":
        return "LOW", "opus"  # force the YouTube source, best lossy rendition
    if tier == "low":
        return "LOW", "opus"
    return "LOSSLESS", None


_FLAC_INFO = {"format": "flac", "codec": "flac", "container": "flac", "quality": "Lossless"}
_WEBM_OPUS = {"format": "opus", "codec": "opus", "container": "webm", "quality": "High"}
_CODEC_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CODEC_TTL_S = 3600
_PROBE_TIMEOUT_S = 9.0


def _fallback_codec(track_id: str) -> dict[str, Any]:
    return dict(_FLAC_INFO) if track_id.startswith("st-") else dict(_WEBM_OPUS)


def _detect_codec(first: bytes) -> dict[str, Any] | None:
    """Identify the real codec from the first bytes of the stream."""
    if first[:4] == b"fLaC":
        return dict(_FLAC_INFO)
    if first[:4] == bytes.fromhex("1a45dfa3"):  # EBML -> WebM (YouTube opus)
        return dict(_WEBM_OPUS)
    if first[4:8] == b"ftyp":  # MP4/M4A
        return {"format": "m4a", "codec": "aac", "container": "mp4", "quality": "High"}
    if first[:3] == b"ID3" or first[:1] == b"\xff":  # MP3
        return {"format": "mp3", "codec": "mp3", "container": "mp3", "quality": "High"}
    return None


async def _probe_codec(services: dict[str, Any], track_id: str, quality: str | None) -> dict[str, Any]:
    """Resolve the stream and read its first bytes so the declared codec is real.

    BitChord sets up its decoder from the declared codec, so claiming FLAC on a
    YouTube WebM fallback breaks playback. The probe also warms the resolver
    cache that the subsequent media request reuses.
    """
    override, fmt = _quality_map(quality)
    try:
        response = await services["stream"].stream(
            track_id, "bytes=0-8191", None, quality_override=override, format=fmt
        )
        first = b""
        try:
            async for chunk in response.body_iterator:
                first = chunk
                break
        finally:
            closer = getattr(response.body_iterator, "aclose", None)
            if closer is not None:
                await closer()
        info = _detect_codec(first) or _fallback_codec(track_id)
        # The streamer reports real quality via X-Audio-* headers (cached FLAC,
        # direct or remuxed DASH). Declaring them here feeds BitChord's pipeline
        # diagnostics instead of leaving sample rate / bit depth blank.
        for header, key in (
            ("x-audio-sample-rate", "sampleRate"),
            ("x-audio-bit-depth", "bitDepth"),
        ):
            try:
                value = int(response.headers.get(header) or 0)
            except ValueError:
                value = 0
            if value > 0:
                info[key] = value
        return info
    except Exception as exc:  # noqa: BLE001 - never block playback on a probe
        logger.debug("bitchord codec probe failed for %s: %s", track_id, exc)
        return _fallback_codec(track_id)


async def _codec_info(services: dict[str, Any], track_id: str, quality: str | None) -> dict[str, Any]:
    tier = (quality or "").strip().lower()
    if tier in {"high", "low"}:  # these tiers always stream the YouTube source
        info = dict(_WEBM_OPUS)
        info["quality"] = "High" if tier == "high" else "Low"
        return info
    cached = _CODEC_CACHE.get(track_id)
    if cached and time.monotonic() - cached[0] < _CODEC_TTL_S:
        return cached[1]
    try:
        info = await asyncio.wait_for(
            _probe_codec(services, track_id, quality), timeout=_PROBE_TIMEOUT_S
        )
    except Exception as exc:  # noqa: BLE001 - a slow/dead probe must not 500 the addon contract
        # Not cached: the next /stream tries the probe again. The fallback codec
        # keeps playback alive; BitChord's decoder adapts or BitChord retries.
        logger.debug("codec probe failed/timed out for %s: %s", track_id, exc)
        return _fallback_codec(track_id)
    _CODEC_CACHE[track_id] = (time.monotonic(), info)
    return info


# --- search ------------------------------------------------------------------


def _track(song: dict[str, Any]) -> dict[str, Any]:
    suffix = str(song.get("suffix") or "flac").lower()
    lossless = suffix == "flac" or song.get("contentType") == "audio/flac"
    track: dict[str, Any] = {
        "id": song["id"],
        "title": song.get("title") or "",
        "artist": song.get("displayArtist") or song.get("artist") or "",
        "album": song.get("album") or "",
        "duration": song.get("duration") or 0,
        "format": suffix,
        "audioQuality": "LOSSLESS" if lossless else "HIGH",
    }
    if song.get("coverArt"):
        track["artworkURL"] = song["coverArt"]
    return track


async def _addon_search(services: dict[str, Any], query: str) -> list[dict[str, Any]]:
    tracks: list[dict[str, Any]] = []
    seen: set[str] = set()
    spotify = services["spotify"]
    try:
        _, _, raw_tracks, _ = await spotify.search_all(query, limit=15)
        for item in raw_tracks:
            song = song_from_spotify(item)
            if song.get("id") and song["id"] not in seen:
                seen.add(song["id"])
                tracks.append(_track(song))
    except Exception as exc:  # noqa: BLE001 - YouTube still answers
        logger.debug("bitchord spotify search failed: %s", exc)
    try:
        for item in await services["ytmusic"].search_tracks(query, limit=10):
            song = song_from_yt(item)
            if song.get("id") and song["id"] not in seen:
                seen.add(song["id"])
                tracks.append(_track(song))
    except Exception as exc:  # noqa: BLE001
        logger.debug("bitchord youtube search failed: %s", exc)
    return tracks


# --- routing -----------------------------------------------------------------


def _route(path: str) -> tuple[str, str] | None:
    """Split the path into (action, arg), honouring the optional secret segment."""
    segments = [segment for segment in path.split("/") if segment]
    if settings.bitchord_secret:
        if not segments or segments[0] != settings.bitchord_secret:
            return None
        segments = segments[1:]
    if not segments:
        return None
    head = segments[0]
    if head == "manifest.json":
        return ("manifest", "")
    if head == "search":
        return ("search", "")
    if head in {"stream", "media"} and len(segments) >= 2:
        return (head, segments[1])
    return None


@router.api_route("/{path:path}", methods=["GET", "HEAD"])
async def dispatch(path: str, request: Request) -> Response:
    route = _route(path)
    if route is None:
        return Response(status_code=404)
    action, arg = route
    if action == "manifest":
        return JSONResponse(_MANIFEST, headers={"Cache-Control": "public, max-age=300"})
    services = _services(request)
    params = request.query_params

    if action == "search":
        query = (params.get("q") or params.get("query") or "").strip()
        if not query:
            return JSONResponse({"tracks": []})
        return JSONResponse({"tracks": await _addon_search(services, query)})

    if action == "stream":
        track_id = arg
        quality = params.get("quality") or "lossless"
        exp = int(time.time()) + _MEDIA_TTL_S
        url = (
            f"{_public_base(request)}{_secret_prefix()}/media/{quote(track_id)}"
            f"?exp={exp}&sig={_sign(track_id, exp)}&quality={quote(quality)}"
        )
        codec = await _codec_info(services, track_id, quality)
        return JSONResponse({"url": url, "manifest": "none", "encrypted": False, **codec})

    if action == "media":
        track_id = arg
        if not _media_allowed(track_id, params.get("exp"), params.get("sig")):
            return Response(status_code=403)
        logger.info(
            "bitchord-media id=%s range=%r quality=%s ua=%r",
            track_id, request.headers.get("range"), params.get("quality"),
            request.headers.get("user-agent"),
        )
        override, fmt = _quality_map(params.get("quality"))
        try:
            return await services["stream"].stream(
                track_id,
                request.headers.get("range"),
                None,
                quality_override=override,
                format=fmt,
                # BitChord seeks with HTTP Range, so never hand it an unseekable
                # DASH remux: wait for the seekable FLAC cache, else YouTube.
                require_seekable=True,
                # YouTube already serves opus for the high/low tiers; re-encoding
                # it would drop Accept-Ranges and break seeking.
                transcode=False,
            )
        except SubsonicError:
            return Response(status_code=404)
    return Response(status_code=404)
