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
_MEDIA_TTL_S = 1800  # signed media URLs live 30 minutes (BitChord caches 5 min)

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
    """BitChord quality tier -> (stream quality_override, YouTube format)."""
    tier = (quality or "").strip().lower()
    if tier == "high":
        return "LOW", "opus"  # force the YouTube source, best lossy rendition
    if tier == "low":
        return "LOW", "opus"
    return None, None  # lossless: honour the server's FLAC quality


def _codec_info(track_id: str, suffix: str, quality: str | None) -> dict[str, Any]:
    override, fmt = _quality_map(quality)
    if override:
        codec = "opus" if fmt == "opus" else "aac"
        return {
            "format": fmt or "opus",
            "codec": codec,
            "container": "ogg" if codec == "opus" else "mp4",
            "quality": "High" if (quality or "").lower() == "high" else "Low",
        }
    if suffix == "flac":
        return {"format": "flac", "codec": "flac", "container": "flac", "quality": "Lossless"}
    return {"format": suffix or "opus", "codec": "opus", "container": "ogg", "quality": "High"}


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
        meta = await services["stream"].song_meta(track_id, None)
        suffix = str((meta or {}).get("suffix") or ("flac" if track_id.startswith("st-") else "opus"))
        exp = int(time.time()) + _MEDIA_TTL_S
        url = (
            f"{_public_base(request)}{_secret_prefix()}/media/{quote(track_id)}"
            f"?exp={exp}&sig={_sign(track_id, exp)}&quality={quote(params.get('quality') or 'lossless')}"
        )
        return JSONResponse({"url": url, "manifest": "none", "encrypted": False, **_codec_info(track_id, suffix, params.get("quality"))})

    if action == "media":
        track_id = arg
        if not _media_allowed(track_id, params.get("exp"), params.get("sig")):
            return Response(status_code=403)
        override, fmt = _quality_map(params.get("quality"))
        try:
            return await services["stream"].stream(
                track_id,
                request.headers.get("range"),
                None,
                quality_override=override,
                format=fmt,
                fast_start=True,
            )
        except SubsonicError:
            return Response(status_code=404)
    return Response(status_code=404)
