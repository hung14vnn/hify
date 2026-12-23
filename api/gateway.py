"""OpenSubsonic gateway for third-party clients (Symfonium, DSub, Feishin, ...).

The existing `/rest` API is tailored to hify's web player: it uses bearer sessions,
direct CDN cover URLs and custom shelves. This module adapts the same services to
the standard OpenSubsonic contract:

* standard `u`/`t`/`s`, `u`/`p` and `apiKey` authentication (see `auth.py`);
* `.view` endpoint suffix, `f=json|xml|jsonp`, OpenSubsonic response envelope;
* cover art as opaque IDs served through `/rest/getCoverArt` (no external URLs
  leaking to clients that treat `coverArt` strictly as an ID);
* web-app charts, mixes, radios and discoveries exposed as ordinary playlists,
  album lists, indexes and search results so any client can browse them;
* `maxBitRate` / `timeOffset` / `format` translated onto the existing streamer.

Mounted at `/subsonic` (and `/gateway`): clients configure
`https://host/subsonic` and append `/rest/<endpoint>` as usual.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import time
from typing import Any, AsyncIterator, Callable, Coroutine
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

import db
import recommend
import subsonic as core
from auth import current_user
from config import settings
from errors import SubsonicError
from models import album_from_spotify, artist_from_spotify, song_from_spotify, song_from_yt
from providers import streaming
from providers.meta import remember_library_songs

logger = logging.getLogger(__name__)
router = APIRouter()

API_VERSION = "1.16.1"
SERVER_TYPE = "hify"
SERVER_VERSION = "1.0.0"
_COVER_PREFIX = "ca-"
_COVER_CDN_SUFFIXES = (
    ".scdn.co", ".googleusercontent.com", ".ggpht.com", ".ytimg.com",
    ".youtube.com", ".spotifycdn.com",
)

# Mirrors web/src/lib/genres.ts and its Spotify search aliases.
_GENRES = (
    "Pop", "Asian Music", "Alternative", "R&B", "Dance", "Rap/Hip Hop", "Rock",
    "Electronic", "K-Pop", "V-Pop", "J-Pop", "Indie", "Country", "Classical",
    "Jazz", "Latin", "Metal", "Acoustic", "Chill", "Soundtracks", "Blues",
    "Reggae", "Punk", "Folk",
)
_GENRE_ALIASES = {"V-Pop": "Nhạc Việt", "Asian Music": "Asian Pop"}

_VIRTUAL_CHARTS = {
    "vh-top50-vn": ("Top 50 · Việt Nam", "Top 50 YouTube Music Việt Nam", core._TOP50_PLAYLISTS["vn"]),
    "vh-top50-global": ("Top 50 · Global", "Top 50 YouTube Music Global", core._TOP50_PLAYLISTS["global"]),
    "vh-new-vn": ("New Music Friday · VN", "Nhạc mới mỗi thứ Sáu tại Việt Nam", core._NEW_RELEASE_PLAYLISTS["vn"]),
    "vh-new-global": ("New Music Friday · Global", "Nhạc mới mỗi thứ Sáu toàn cầu", core._NEW_RELEASE_PLAYLISTS["global"]),
}

_NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --- basics ------------------------------------------------------------------


def _services(request: Request) -> dict[str, Any]:
    return request.app.state.services


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    return max(low, min(_int(value, default), high))


def _clean(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


def _payload(response: JSONResponse | dict[str, Any]) -> dict[str, Any]:
    data = json.loads(response.body) if isinstance(response, JSONResponse) else response
    body = data.get("subsonic-response", data) if isinstance(data, dict) else {}
    return {
        key: value
        for key, value in body.items()
        if key not in {"status", "version", "type", "serverVersion", "openSubsonic", "error"}
    }


class _Params:
    """QueryParams view with per-call overrides for reusing core endpoints."""

    def __init__(self, base: Any, overrides: dict[str, Any]) -> None:
        self._base = base
        self._overrides = overrides

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._overrides:
            value = self._overrides[key]
            if isinstance(value, list):
                return value[0] if value else default
            return value
        return self._base.get(key, default)

    def getlist(self, key: str) -> list[str]:
        if key in self._overrides:
            value = self._overrides[key]
            return list(value) if isinstance(value, list) else [str(value)]
        return self._base.getlist(key)

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def __contains__(self, key: object) -> bool:
        return key in self._overrides or key in self._base


class _ParamsRequest:
    def __init__(self, request: Request, **overrides: Any) -> None:
        self._base = request
        self.query_params = _Params(request.query_params, overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


async def _core(name: str, request: Request, user: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return _payload(await getattr(core, name)(_ParamsRequest(request, **overrides), user=user))


# --- cover art ---------------------------------------------------------------


def encode_cover(url: Any) -> str | None:
    """Turn a remote artwork URL into a stable, opaque OpenSubsonic coverArt ID."""
    if url is None:
        return None
    text = str(url)
    if not text:
        return None
    if text.startswith("http://") or text.startswith("https://"):
        return _COVER_PREFIX + base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")
    return text


def decode_cover(cover_id: str) -> str | None:
    if not cover_id.startswith(_COVER_PREFIX):
        return None
    body = cover_id[len(_COVER_PREFIX):]
    try:
        padded = body + "=" * (-len(body) % 4)
        url = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return None
    return url


def _resized_cover(url: str, size: int | None) -> str:
    if not size or size <= 0:
        return url
    size = max(64, min(size, 1200))
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith("googleusercontent.com") or host.endswith("ggpht.com"):
        if re.search(r"=w\d+-h\d+", url):
            return re.sub(r"=w\d+-h\d+[^?#]*", f"=w{size}-h{size}-l90-rj", url)
        if re.search(r"=s\d+", url):
            return re.sub(r"=s\d+[^?#]*", f"=s{size}", url)
        if "=" not in url:
            return f"{url}=w{size}-h{size}-l90-rj"
    elif host.endswith("ytimg.com"):
        replacement = "/maxresdefault.jpg" if size >= 600 else "/hqdefault.jpg"
        return re.sub(r"/(default|mqdefault|hqdefault|sddefault|maxresdefault)\.jpg", replacement, url)
    return url


# --- entity normalizers -----------------------------------------------------


def _song(item: dict[str, Any], *, parent: str | None = None) -> dict[str, Any]:
    return _clean(
        {
            "id": item.get("id"),
            "parent": parent or item.get("albumId") or item.get("artistId") or "1",
            "isDir": False,
            "title": item.get("title") or "",
            "album": item.get("album") or "",
            "artist": item.get("artist") or "Unknown Artist",
            "albumId": item.get("albumId"),
            "artistId": item.get("artistId"),
            "track": item.get("track"),
            "discNumber": item.get("discNumber"),
            "year": item.get("year"),
            "coverArt": encode_cover(item.get("coverArt")),
            "duration": item.get("duration"),
            "suffix": item.get("suffix") or "flac",
            "contentType": item.get("contentType") or "audio/flac",
            "type": "music",
            "mediaType": "song",
            "isVideo": False,
            "channelCount": 2,
            # Neutral gain: the server does not apply ReplayGain yet, but advertises
            # the OpenSubsonic field so clients like Arpeggi handle it uniformly.
            "replayGain": {
                "trackGain": 0.0,
                "albumGain": 0.0,
                "trackPeak": 1.0,
                "albumPeak": 1.0,
                "baseGain": 0.0,
            },
            "displayArtist": item.get("displayArtist"),
            "artists": item.get("artists"),
            "isrc": item.get("isrc"),
            "starred": item.get("starred"),
            "played": item.get("played"),
        }
    )


def _songs(items: list[dict[str, Any]], *, parent: str | None = None) -> list[dict[str, Any]]:
    return [_song(item, parent=parent) for item in items if isinstance(item, dict) and item.get("id")]


def _directory_child(item: dict[str, Any]) -> dict[str, Any]:
    return _clean(
        {
            "id": item.get("id"),
            "parent": "1",
            "title": item.get("name") or item.get("title") or "",
            "isDir": True,
            "artist": item.get("artist"),
            "coverArt": encode_cover(item.get("coverArt")),
            "year": item.get("year"),
        }
    )


def _album(item: dict[str, Any]) -> dict[str, Any]:
    out = _clean(
        {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "artist": item.get("artist") or "Unknown Artist",
            "artistId": item.get("artistId"),
            "coverArt": encode_cover(item.get("coverArt")),
            "songCount": item.get("songCount"),
            "duration": item.get("duration"),
            "year": item.get("year"),
            "genre": item.get("genre"),
            "created": item.get("created"),
            "starred": item.get("starred"),
            "playCount": item.get("playCount"),
            "played": item.get("played"),
        }
    )
    if "song" in item:
        out["song"] = _songs(item["song"] or [], parent=out.get("id"))
    return out


def _albums(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_album(item) for item in items if isinstance(item, dict) and item.get("id")]


def _artist(item: dict[str, Any]) -> dict[str, Any]:
    cover = encode_cover(item.get("coverArt"))
    out = _clean(
        {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "coverArt": cover,
            # Clients treat artistImageUrl as a coverArt ID too; keep it opaque.
            "artistImageUrl": cover,
            "albumCount": item.get("albumCount"),
            "starred": item.get("starred"),
        }
    )
    if "album" in item:
        out["album"] = _albums(item["album"] or [])
    return out


def _artists(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_artist(item) for item in items if isinstance(item, dict) and item.get("id")]


def _playlist(item: dict[str, Any]) -> dict[str, Any]:
    out = _clean(
        {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "owner": item.get("owner") or "hify",
            "public": bool(item.get("public", True)),
            "comment": item.get("comment") or "",
            "songCount": item.get("songCount", 0),
            "duration": item.get("duration", 0),
            "coverArt": encode_cover(item.get("coverArt")),
            "created": item.get("created") or _NOW,
            "changed": item.get("changed") or _NOW,
        }
    )
    if "entry" in item:
        out["entry"] = _songs(item["entry"] or [])
    return out


# --- response serialization -------------------------------------------------


def _xml_escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _xml_node(name: str, value: Any) -> str:
    if isinstance(value, list):
        # OpenSubsonic XML wraps artist lists in <artists><artist .../></artists>.
        if name in {"artists", "albumArtists"}:
            return _xml_node(name, {"artist": value})
        return "".join(_xml_node(name, item) for item in value)
    if isinstance(value, dict):
        attrs: list[str] = []
        children: list[str] = []
        for key, item in value.items():
            if key.startswith("@"):
                attrs.append(f'{_xml_escape(key[1:])}={_xml_escape(item)}')
            elif isinstance(item, list):
                children.append(_xml_node(key, item))
            elif isinstance(item, dict) and any(isinstance(v, (list, dict)) for v in item.values()):
                children.append(_xml_node(key, item))
            elif isinstance(item, dict):
                nested = " ".join(
                    f'{_xml_escape(k)}="{_xml_escape("true" if v is True else "false" if v is False else v)}"'
                    for k, v in item.items()
                    if v is not None
                )
                children.append(f"<{_xml_escape(key)} {nested}/>")
            elif item is not None:
                text = "true" if item is True else "false" if item is False else str(item)
                attrs.append(f'{_xml_escape(key)}="{_xml_escape(text)}"')
        head = f"<{_xml_escape(name)}" + (" " + " ".join(attrs) if attrs else "")
        return f"{head}/>" if not children else f"{head}>" + "".join(children) + f"</{_xml_escape(name)}>"
    if value is None:
        return ""
    text = "true" if value is True else "false" if value is False else str(value)
    return f"<{_xml_escape(name)}>{_xml_escape(text)}</{_xml_escape(name)}>"


def _to_xml(envelope: dict[str, Any]) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>' + _xml_node("subsonic-response", envelope)


def _error(exc: SubsonicError, request: Request) -> Response:
    body = {
        "status": "failed",
        "version": API_VERSION,
        "type": SERVER_TYPE,
        "serverVersion": SERVER_VERSION,
        "openSubsonic": True,
        "error": {"code": exc.code, "message": exc.message},
    }
    return _respond(body, request)


def _respond(envelope: dict[str, Any], request: Request) -> Response:
    fmt = (request.query_params.get("f") or "xml").lower()
    if fmt == "xml":
        return Response(_to_xml(envelope), media_type="text/xml; charset=utf-8")
    wrapped = {"subsonic-response": envelope}
    if fmt == "jsonp":
        callback = re.sub(r"[^\w.$]", "", request.query_params.get("callback") or "callback") or "callback"
        return PlainTextResponse(
            f"{callback}({json.dumps(wrapped, ensure_ascii=False)})",
            media_type="application/javascript",
        )
    return JSONResponse(wrapped)


def _ok(**payload: Any) -> Response:
    return JSONResponse({"subsonic-response": {"status": "ok", "version": API_VERSION, **payload}})


_AUDIO_INFO_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None


async def _audio_info() -> dict[str, dict[str, Any]]:
    """Real bit/depth/size for FLAC-cached tracks (refreshed at most once a minute)."""
    global _AUDIO_INFO_CACHE
    if _AUDIO_INFO_CACHE and time.monotonic() - _AUDIO_INFO_CACHE[0] < 60:
        return _AUDIO_INFO_CACHE[1]
    info: dict[str, dict[str, Any]] = {}
    try:
        for track_key, size, sample_rate, bit_depth in await db.flac_meta_rows():
            item: dict[str, Any] = {}
            if size:
                item["size"] = size
            if sample_rate:
                item["samplingRate"] = sample_rate
            if bit_depth:
                item["bitDepth"] = bit_depth
            if item:
                info[track_key] = item
    except Exception as exc:  # noqa: BLE001 - metadata is best-effort
        logger.debug("gateway FLAC metadata failed: %s", exc)
    _AUDIO_INFO_CACHE = (time.monotonic(), info)
    return info


def _enrich_audio(node: Any, info: dict[str, dict[str, Any]]) -> None:
    if isinstance(node, dict):
        if node.get("isDir") is False and isinstance(node.get("id"), str):
            extra = info.get(node["id"])
            if extra:
                node.update(extra)
                duration = node.get("duration")
                if extra.get("size") and isinstance(duration, (int, float)) and duration > 0:
                    node.setdefault("bitRate", round(extra["size"] * 8 / duration / 1000))
        for value in node.values():
            _enrich_audio(value, info)
    elif isinstance(node, list):
        for item in node:
            _enrich_audio(item, info)


def _cover_url(request: Request, cover_id: str, size: int = 600) -> str:
    """Absolute, authenticated URL for an opaque `ca-...` cover ID."""
    base = settings.public_base_url or str(request.base_url).rstrip("/")
    auth = {
        key: request.query_params.get(key)
        for key in ("apiKey", "u", "p", "t", "s", "v", "c")
        if request.query_params.get(key)
    }
    return f"{base}/subsonic/rest/getCoverArt?{urlencode({**auth, 'id': cover_id, 'size': size})}"


def _fix_image_urls(node: Any, request: Request) -> None:
    """OpenSubsonic `*ImageUrl` fields are URLs, not coverArt IDs."""
    if isinstance(node, dict):
        for key in ("largeImageUrl", "smallImageUrl", "artistImageUrl"):
            value = node.get(key)
            if isinstance(value, str) and value.startswith(_COVER_PREFIX):
                node[key] = _cover_url(request, value, 600 if key == "largeImageUrl" else 300)
        for value in node.values():
            _fix_image_urls(value, request)
    elif isinstance(node, list):
        for item in node:
            _fix_image_urls(item, request)


def _finalize(
    result: Response | dict[str, Any], request: Request, audio_info: dict[str, dict[str, Any]] | None = None
) -> Response:
    if isinstance(result, Response):
        if not isinstance(result, JSONResponse):
            return result  # binary: stream / download / getCoverArt
        data = json.loads(result.body).get("subsonic-response", {})
        body = {key: value for key, value in data.items() if key not in {"status", "version"}}
    else:
        body = result
    _fix_image_urls(body, request)
    if audio_info:
        _enrich_audio(body, audio_info)
    envelope = {
        "status": "ok",
        "version": API_VERSION,
        "type": SERVER_TYPE,
        "serverVersion": SERVER_VERSION,
        "openSubsonic": True,
        **body,
    }
    return _respond(envelope, request)


# --- web-app shelves as standard catalog ------------------------------------


def _stub(playlist_id: str, name: str, comment: str = "", cover: str | None = None,
          song_count: int = 0, duration: int = 0, owner: str = "hify") -> dict[str, Any]:
    return _playlist(
        {
            "id": playlist_id,
            "name": name,
            "comment": comment,
            "coverArt": cover,
            "songCount": song_count,
            "duration": duration,
            "owner": owner,
            "public": True,
        }
    )


def _artists_from_history(songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn recently played songs into artist entries for getIndexes."""
    found: dict[str, dict[str, Any]] = {}
    for song in songs:
        for entry in song.get("artists") or []:
            aid, name = entry.get("id"), entry.get("name")
            if isinstance(aid, str) and isinstance(name, str) and aid.startswith("sa-"):
                found.setdefault(aid, {"id": aid, "name": name})
        name = str(song.get("artist") or "").strip()
        aid = song.get("artistId")
        if name and name.lower() not in {"unknown", "unknown artist"}:
            key = aid if isinstance(aid, str) and aid.startswith("sa-") else name
            found.setdefault(key, {"id": key, "name": name})
    return list(found.values())


async def _indexes(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    uid = user["user_id"]
    starred, recent = await asyncio.gather(
        db.list_stars("artist", uid), db.history_list(uid, 150, 0), return_exceptions=True
    )
    artists = list(starred) if isinstance(starred, list) else []
    if isinstance(recent, list):
        remember_library_songs(uid, recent)
        known = {item["id"].lower() for item in artists}
        for item in _artists_from_history(recent):
            if item["id"].lower() not in known:
                artists.append(item)
                known.add(item["id"].lower())
    buckets: dict[str, list[dict[str, Any]]] = {}
    for artist in artists:
        name = str(artist.get("name") or "")
        letter = re.sub(r"^(the|el|la|los|las|le|les)\s+", "", name, flags=re.I)[:1].upper() or "#"
        if not letter.isalpha():
            letter = "#"
        buckets.setdefault(letter, []).append(_artist(artist))
    return {
        "indexes": {
            "shortcut": [
                {"id": pid, "name": title}
                for pid, (title, _, _) in _VIRTUAL_CHARTS.items()
            ],
            "index": [{"name": key, "artist": buckets[key]} for key in sorted(buckets)],
            "lastModified": str(int(time.time() * 1000)),
            "ignoredArticles": "The El La Los Las Le Les",
        }
    }


async def _virtual_playlist(request: Request, user: dict[str, Any], playlist_id: str) -> dict[str, Any] | None:
    """Resolve a hify Home shelf ID into an ordinary OpenSubsonic playlist."""
    uid = user["user_id"]
    services = _services(request)
    if playlist_id in _VIRTUAL_CHARTS:
        name, comment, spotify_id = _VIRTUAL_CHARTS[playlist_id]
        songs = await core._playlist_songs(services, spotify_id, 100)
        return _playlist(_stub(playlist_id, name, comment, songs[0].get("coverArt") if songs else None) | {"entry": songs})
    if playlist_id == "vh-discover-weekly":
        songs = await recommend.discover_songs(services, uid)
        return _playlist(_stub(playlist_id, "Discover Weekly", "Gợi ý riêng mỗi tuần") | {"entry": songs})
    if playlist_id.startswith("vh-daily-mix-"):
        try:
            index = int(playlist_id.removeprefix("vh-daily-mix-"))
        except ValueError:
            return None
        songs = await recommend.daily_mix_songs(services, uid, index)
        return _playlist(_stub(playlist_id, f"Daily Mix {index}", "Nhạc theo thói quen nghe của bạn") | {"entry": songs})
    return None


async def _curated_playlists(request: Request, user: dict[str, Any]) -> list[dict[str, Any]]:
    uid = user["user_id"]
    services = _services(request)

    async def chart(pid: str, title: str, comment: str, spotify_id: str) -> dict[str, Any]:
        try:
            playlist = await core._discovery_playlist(services, spotify_id)
            tracks = [t for t in playlist.get("_tracks") or [] if t.get("id")]
            images = (tracks[0].get("album") or {}).get("images") or [] if tracks else []
            return _stub(
                pid, title, comment,
                cover=images[0].get("url") if images else None,
                song_count=len(tracks),
                duration=sum(round((t.get("duration_ms") or 0) / 1000) for t in tracks),
            )
        except Exception as exc:  # noqa: BLE001 - a dead chart still shows its card
            logger.debug("gateway chart %s failed: %s", pid, exc)
            return _stub(pid, title, comment, song_count=50)

    curated = await asyncio.gather(
        *(chart(pid, title, comment, spotify_id)
          for pid, (title, comment, spotify_id) in _VIRTUAL_CHARTS.items())
    )

    async def safe(name: str, fn: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
        try:
            return await fn()
        except Exception as exc:  # noqa: BLE001 - a slow shelf never breaks Playlists
            logger.debug("gateway shelf %s failed: %s", name, exc)
            return None

    discover, mixes, radios, trending = await asyncio.gather(
        safe("discover", lambda: recommend.discover_songs(services, uid)),
        safe("mixes", lambda: recommend.daily_mixes(services, uid)),
        safe("radios", lambda: core.for_you_radios(_ParamsRequest(request), user=user)),
        safe("trending", lambda: core.trending_playlists(_ParamsRequest(request), user=user)),
    )
    if isinstance(discover, list):
        curated.append(_stub("vh-discover-weekly", "Discover Weekly", "Gợi ý riêng mỗi tuần",
                             song_count=len(discover), duration=sum(int(s.get("duration") or 0) for s in discover)))
    if isinstance(mixes, dict):
        for card in mixes.get("mix") or []:
            images = card.get("images") or []
            curated.append(
                _stub(
                    f"vh-daily-mix-{card['index']}",
                    card.get("name") or f"Daily Mix {card['index']}",
                    card.get("subtitle") or "",
                    cover=images[0] if images else None,
                )
            )
    for group in (radios, trending):
        if isinstance(group, dict):
            curated.extend(_playlist(item) for item in group.get("playlist") or [])
    return curated


# --- handlers ----------------------------------------------------------------


async def h_ping(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return {}


async def h_get_open_subsonic_extensions(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    """Public extension discovery (must not require auth per OpenSubsonic spec)."""
    return {
        "openSubsonicExtensions": [
            {"name": "apiKeyAuth", "versions": [1]},
            {"name": "transcodeOffset", "versions": [1]},
            {"name": "topSongsByArtistId", "versions": [1]},
        ]
    }


async def h_get_license(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return {"license": {"valid": True, "email": user.get("email") or "", "licenseExpires": "never"}}


async def h_get_user(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("get_user", request, user)


async def h_get_music_folders(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return {"musicFolders": {"musicFolder": [{"id": 1, "name": SERVER_TYPE}]}}


async def h_get_indexes(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _indexes(request, user)


async def h_get_artists(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_artists", request, user)
    artists: list[dict[str, Any]] = []
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in data.get("artists", {}).get("index") or []:
        for raw in item.get("artist") or []:
            normalized = _artist(raw)
            artists.append(normalized)
            letter = re.sub(r"^(the|el|la|los|las|le|les)\s+", "", normalized.get("name", ""), flags=re.I)[:1].upper() or "#"
            if not letter.isalpha():
                letter = "#"
            buckets.setdefault(letter, []).append(normalized)
    return {
        "artists": {
            "ignoredArticles": "The El La Los Las Le Les",
            "index": [{"name": key, "artist": buckets[key]} for key in sorted(buckets)],
            "lastModified": str(int(time.time() * 1000)),
        }
    }


async def h_get_music_directory(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    item_id = (request.query_params.get("id") or "").strip()
    if not item_id:
        raise SubsonicError(70, "Directory not found")
    virtual = await _virtual_playlist(request, user, item_id)
    if virtual is not None:
        return {
            "directory": {
                "id": item_id,
                "name": virtual["name"],
                "child": _songs(virtual.get("entry") or []),
            }
        }
    if item_id.startswith("sl-"):
        album = await _core("get_album", request, user, id=item_id)
        entry = album.get("album") or {}
        children = _songs(entry.get("song") or [], parent=item_id)
        return {"directory": {"id": item_id, "name": entry.get("name") or "", "child": children}}
    if item_id.startswith("pl-") or item_id.startswith("spotify-playlist-"):
        playlist = await _core("get_playlist", request, user, id=item_id)
        entry = playlist.get("playlist") or {}
        return {"directory": {"id": item_id, "name": entry.get("name") or "", "child": _songs(entry.get("entry") or [])}}
    artist = await _core("get_artist", request, user, id=item_id)
    entry = artist.get("artist") or {}
    return {
        "directory": {
            "id": item_id,
            "name": entry.get("name") or "",
            "child": [_directory_child(item) for item in entry.get("album") or []],
        }
    }


async def h_get_artist(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_artist", request, user)
    return {"artist": _artist(data.get("artist") or {})}


async def h_get_album(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_album", request, user)
    return {"album": _album(data.get("album") or {})}


async def h_get_song(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    song_id = (request.query_params.get("id") or "").strip()
    song = await _services(request)["stream"].song_meta(song_id, user["user_id"])
    if not song:
        raise SubsonicError(70, "Song not found")
    return {"song": _song(song)}


async def h_get_artist_info(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    artist_id = (request.query_params.get("id") or "").strip()
    count = _clamp(request.query_params.get("count"), 10, 1, 30)
    info: dict[str, Any] = {"similarArtist": [], "similarSong": []}
    name = ""
    if artist_id:
        try:
            data = await _core("get_artist", request, user, id=artist_id)
            entry = data.get("artist") or {}
            name = str(entry.get("name") or "")
            cover = encode_cover(entry.get("coverArt"))
            if cover:
                info["largeImageUrl"] = cover
                info["smallImageUrl"] = cover
        except SubsonicError:
            pass
    if name:
        services = _services(request)
        spotify_id = artist_id.removeprefix("sa-")
        needle = name.strip().lower()

        async def similar_artists() -> list[dict[str, Any]]:
            raw, _ = await services["spotify"].search_artists(name, limit=count + 3)
            candidates = [
                artist_from_spotify(item)
                for item in raw
                if str(item.get("id") or "") != spotify_id
                and str(item.get("name") or "").strip().lower() != needle
            ]
            return _artists(candidates[:count])

        async def top_songs() -> list[dict[str, Any]]:
            data = await _core("get_top_songs", request, user, artist=name, count=str(count))
            return _songs(data.get("topSongs", {}).get("song") or [])

        async def safe(fn: Callable[[], Coroutine[Any, Any, Any]], fallback: Any) -> Any:
            try:
                return await asyncio.wait_for(fn(), timeout=6.0)
            except Exception as exc:  # noqa: BLE001 - artist page never blocks on extras
                logger.debug("gateway artist info extra failed: %s", exc)
                return fallback

        info["similarArtist"], info["similarSong"] = await asyncio.gather(
            safe(similar_artists, []), safe(top_songs, [])
        )
    return {"artistInfo2": _clean(info)} if "getArtistInfo2" in (request.url.path or "") else {"artistInfo": _clean(info)}


async def h_get_album_info(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_album", request, user)
    album = data.get("album") or {}
    cover = album.get("coverArt")
    info = _clean(
        {
            "notes": "",
            "largeImageUrl": cover,
            "smallImageUrl": cover,
            "musicBrainzId": None,
        }
    )
    return {"albumInfo2": info} if "getAlbumInfo2" in (request.url.path or "") else {"albumInfo": info}


async def _library_search_async(user: dict[str, Any], artist_count: int, artist_offset: int,
                                album_count: int, album_offset: int,
                                song_count: int, song_offset: int) -> dict[str, Any]:
    uid = user["user_id"]
    a, b, c, recent = await asyncio.gather(
        db.list_stars("artist", uid),
        db.list_stars("album", uid),
        db.list_stars("song", uid),
        db.history_list(uid, 200, 0),
    )
    remember_library_songs(uid, c + recent)
    result: dict[str, Any] = {
        "artist": _artists(a[artist_offset:artist_offset + artist_count]),
        "album": _albums(b[album_offset:album_offset + album_count]),
    }
    if song_count:
        seen: set[str] = set()
        merged: list[dict[str, Any]] = []
        for item in c + recent:
            if item.get("id") in seen:
                continue
            seen.add(item["id"])
            merged.append(item)
        result["song"] = _songs(merged[song_offset:song_offset + song_count])
    return result


def _dedupe_key(item: dict[str, Any]) -> tuple[str, str]:
    title = re.sub(r"[^a-z0-9]+", "", str(item.get("title") or "").lower())
    artist = re.sub(r"[^a-z0-9]+", "", str(item.get("artist") or "").lower())
    return title, artist


async def h_search3(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    params = request.query_params
    query = (params.get("query") or "").strip()
    artist_count = _clamp(params.get("artistCount"), 20, 0, 100)
    album_count = _clamp(params.get("albumCount"), 20, 0, 100)
    song_count = _clamp(params.get("songCount"), 20, 0, 100)
    artist_offset = max(0, _int(params.get("artistOffset"), 0))
    album_offset = max(0, _int(params.get("albumOffset"), 0))
    song_offset = max(0, _int(params.get("songOffset"), 0))
    if not query:
        return {"searchResult3": await _library_search_async(
            user, artist_count, artist_offset, album_count, album_offset, song_count, song_offset
        )}
    services = _services(request)
    spotify = services["spotify"]
    offsets = artist_offset or album_offset or song_offset
    # Reserve roughly a third of the song budget for YouTube Music so searches
    # always surface YT-only tracks, like the web app's Source switch.
    yt_quota = max(1, song_count // 3) if song_count >= 2 else 0
    spotify_quota = max(song_count - yt_quota, 1) if song_count else 0

    async def yt_lookup() -> list[dict[str, Any]]:
        if not yt_quota:
            return []
        try:
            return await services["ytmusic"].search_tracks(query, limit=yt_quota + song_offset + 5)
        except Exception as exc:  # noqa: BLE001 - Spotify results still stand
            logger.debug("gateway YouTube search failed: %s", exc)
            return []

    all_tracks: list[dict[str, Any]] = []
    if offsets:
        artists, albums, tracks, playlists, yt_tracks = await asyncio.gather(
            spotify.search_artists(query, limit=artist_count, offset=artist_offset),
            spotify.search_albums(query, limit=album_count, offset=album_offset),
            spotify.search_tracks(query, limit=spotify_quota, offset=song_offset),
            spotify.search_all(query, limit=10),
            yt_lookup(),
            return_exceptions=True,
        )
        raw_artists = artists[0] if isinstance(artists, tuple) else []
        raw_albums = albums[0] if isinstance(albums, tuple) else []
        raw_tracks = tracks[0] if isinstance(tracks, tuple) else []
        raw_playlists = playlists[3] if isinstance(playlists, tuple) else []
    else:
        limit = min(max(artist_count, album_count, spotify_quota, 20), 100)
        catalog, yt_tracks = await asyncio.gather(
            spotify.search_all(query, limit=limit), yt_lookup(), return_exceptions=True
        )
        raw_artists, raw_albums, all_tracks, raw_playlists = (
            catalog if isinstance(catalog, tuple) else ([], [], [], [])
        )
        raw_tracks = all_tracks[:spotify_quota]

    songs = [song_from_spotify(item) for item in raw_tracks[:spotify_quota]]
    seen = {_dedupe_key(item) for item in songs}
    for item in (yt_tracks if isinstance(yt_tracks, list) else [])[song_offset:]:
        song = song_from_yt(item)
        key = _dedupe_key(song)
        if key[0] and key not in seen:
            seen.add(key)
            songs.append(song)
            if len(songs) >= song_count:
                break
    # Top up from Spotify if YouTube returned nothing/fewer than its quota.
    if len(songs) < song_count and all_tracks:
        for item in all_tracks:
            song = song_from_spotify(item)
            key = _dedupe_key(song)
            if key[0] and key not in seen:
                seen.add(key)
                songs.append(song)
                if len(songs) >= song_count:
                    break
    result: dict[str, Any] = {
        "artist": _artists([artist_from_spotify(item) for item in raw_artists[:artist_count]]),
        "album": _albums([album_from_spotify(item) for item in raw_albums[:album_count]]),
        "song": _songs(songs[:song_count]),
    }
    playlist_count = _clamp(params.get("playlistCount"), 0, 0, 50)
    if playlist_count:
        result["playlist"] = [
            core._spotify_search_playlist_json(item) for item in raw_playlists[:playlist_count]
        ]
    return {"searchResult3": result}


async def h_search_legacy(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    result = (await h_search3(request, user))["searchResult3"]
    key = "searchResult2" if "search2" in (request.url.path or "") else "searchResult"
    return {key: result}


async def h_get_album_list2(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    params = request.query_params
    size = _clamp(params.get("size"), 10, 0, 500)
    offset = max(0, _int(params.get("offset"), 0))
    kind = params.get("type") or "starred"
    services = _services(request)
    uid = user["user_id"]

    if kind == "byGenre" and (params.get("genre") or "").strip():
        genre = _GENRE_ALIASES.get(params.get("genre"), params.get("genre"))
        tracks, _ = await services["spotify"].search_tracks(genre, limit=size + offset)
        albums: dict[str, dict[str, Any]] = {}
        for track in tracks:
            item = track.get("album") or {}
            if item.get("id"):
                albums.setdefault(item["id"], album_from_spotify(item))
        return {"albumList2": {"album": _albums(list(albums.values())[offset:offset + size])}}

    if kind in {"newest", "frequent", "recent", "random"}:
        pool: list[dict[str, Any]] = []
        if kind == "newest":
            songs = await core._playlist_songs(services, core._NEW_MUSIC_FRIDAY, 60)
        elif kind == "frequent":
            songs = await core._playlist_songs(services, core._TOP50_PLAYLISTS["vn"], 60)
        elif kind == "random":
            songs = _payload(await core.random_songs(_ParamsRequest(request, size="60"), user=user)).get("randomSongs", {}).get("song") or []
        else:
            recent = await db.history_list(uid, 100, 0)
            remember_library_songs(uid, recent)
            songs = recent
        seen: set[str] = set()
        for song in songs:
            album_id = song.get("albumId") or ""
            if not album_id or album_id in seen or not song.get("album"):
                continue
            seen.add(album_id)
            pool.append(
                {
                    "id": album_id,
                    "name": song["album"],
                    "artist": song.get("artist") or "Unknown Artist",
                    "artistId": song.get("artistId"),
                    "coverArt": song.get("coverArt"),
                    "year": song.get("year"),
                    "songCount": 1,
                }
            )
        return {"albumList2": {"album": _albums(pool[offset:offset + size])}}

    data = await _core("get_album_list2", request, user)
    return {"albumList2": {"album": _albums(data.get("albumList2", {}).get("album") or [])}}


async def h_get_album_list(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await h_get_album_list2(request, user)
    return {"albumList": data["albumList2"]}


async def h_get_starred2(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_starred2", request, user)
    starred = data.get("starred2") or {}
    return {
        "starred2": {
            "artist": _artists(starred.get("artist") or []),
            "album": _albums(starred.get("album") or []),
            "song": _songs(starred.get("song") or []),
        }
    }


async def h_get_starred(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await h_get_starred2(request, user)
    return {"starred": data["starred2"]}


async def h_get_top_songs(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    params = request.query_params
    artist = (params.get("artist") or "").strip()
    # OpenSubsonic `topSongsByArtistId` extension: Arpeggi passes `id=sa-...`.
    artist_id = (params.get("id") or "").strip()
    if not artist and artist_id:
        try:
            data = await _core("get_artist", request, user, id=artist_id)
            artist = str((data.get("artist") or {}).get("name") or "")
        except SubsonicError:
            artist = ""
    data = await _core("get_top_songs", request, user, artist=artist)
    songs = data.get("topSongs", {}).get("song") or []
    if not songs and artist:
        tracks, _ = await _services(request)["spotify"].search_tracks(artist, limit=20)
        songs = [song_from_spotify(track) for track in tracks]
    return {"topSongs": {"song": _songs(songs)}}


async def h_get_random_songs(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("random_songs", request, user)
    return {"randomSongs": {"song": _songs(data.get("randomSongs", {}).get("song") or [])}}


async def h_get_similar_songs(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("similar_songs", request, user)
    songs = _songs(data.get("similarSongs2", {}).get("song") or [])
    key = "similarSongs2" if "getSimilarSongs2" in (request.url.path or "") else "similarSongs"
    return {key: {"song": songs}}


async def h_get_recently_played(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("recently_played", request, user)
    return {"recentlyPlayedSongs": {"song": _songs(data.get("recentlyPlayedSongs", {}).get("song") or [])}}


_GENRE_COUNTS_CACHE: tuple[float, dict[str, tuple[int, int]]] | None = None
_GENRE_SEM = asyncio.Semaphore(6)


async def _genre_counts(services: dict[str, Any]) -> dict[str, tuple[int, int]]:
    """Count catalog songs/albums per curated genre (cached for an hour)."""
    global _GENRE_COUNTS_CACHE
    if _GENRE_COUNTS_CACHE and time.monotonic() - _GENRE_COUNTS_CACHE[0] < 3600:
        return _GENRE_COUNTS_CACHE[1]

    async def count_one(name: str) -> tuple[str, tuple[int, int]]:
        async with _GENRE_SEM:
            try:
                query = _GENRE_ALIASES.get(name, name)
                tracks, _ = await services["spotify"].search_tracks(query, limit=50)
                albums = {
                    str((track.get("album") or {}).get("id"))
                    for track in tracks
                    if (track.get("album") or {}).get("id")
                }
                return name, (len(tracks), len(albums))
            except Exception as exc:  # noqa: BLE001 - one dead genre never hides the list
                logger.debug("gateway genre count %s failed: %s", name, exc)
                return name, (0, 0)

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*(count_one(name) for name in _GENRES)), timeout=12.0
        )
        counts = dict(results)
        if any(value[0] > 0 for value in counts.values()):
            _GENRE_COUNTS_CACHE = (time.monotonic(), counts)
            return counts
    except asyncio.TimeoutError:
        pass
    # Never report zero for every genre: clients hide empty genres from Browse.
    return {name: (50, 10) for name in _GENRES}


async def h_get_genres(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    counts = await _genre_counts(_services(request))
    return {
        "genres": {
            "genre": [
                {
                    "value": name,
                    "songCount": counts.get(name, (50, 10))[0],
                    "albumCount": counts.get(name, (50, 10))[1],
                }
                for name in _GENRES
            ]
        }
    }


async def h_get_songs_by_genre(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    genre = (request.query_params.get("genre") or "").strip()
    count = _clamp(request.query_params.get("count"), 20, 1, 100)
    offset = max(0, _int(request.query_params.get("offset"), 0))
    if not genre:
        return {"songsByGenre": {"song": []}}
    query = _GENRE_ALIASES.get(genre, genre)
    tracks, _ = await _services(request)["spotify"].search_tracks(query, limit=count, offset=offset)
    return {"songsByGenre": {"song": _songs([song_from_spotify(item) for item in tracks])}}


async def h_get_playlists(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    own = await _core("get_playlists", request, user)
    items = [_playlist(item) for item in own.get("playlists", {}).get("playlist") or []]
    items.extend(await _curated_playlists(request, user))
    return {"playlists": {"playlist": items}}


async def h_get_playlist(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    playlist_id = (request.query_params.get("id") or "").strip()
    virtual = await _virtual_playlist(request, user, playlist_id)
    if virtual is not None:
        return {"playlist": virtual}
    data = await _core("get_playlist", request, user)
    return {"playlist": _playlist(data.get("playlist") or {})}


async def h_create_playlist(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("create_playlist", request, user)
    return {"playlist": _playlist(data.get("playlist") or {})}


async def h_update_playlist(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("update_playlist", request, user)


async def h_delete_playlist(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("delete_playlist", request, user)


async def h_get_starred_items(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return {}


async def h_star(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("star", request, user)


async def h_unstar(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("unstar", request, user)


async def h_get_play_queue(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    data = await _core("get_play_queue", request, user)
    queue = data.get("playQueue") or {}
    if "entry" in queue:
        queue["entry"] = _songs(queue["entry"] or [])
        queue.setdefault("username", user.get("username") or "")
        updated = await db.queue_updated_at(user["user_id"])
        if updated:
            queue.setdefault("changed", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(updated)))
            queue.setdefault("changedBy", "hify")
    return {"playQueue": queue} if queue else {}


async def h_save_play_queue(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("save_play_queue", request, user)


async def h_scrobble(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("scrobble", request, user)


async def h_get_now_playing(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return {"nowPlaying": {"entry": []}}


async def h_get_scan_status(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("scan_status", request, user)


async def h_start_scan(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("start_scan", request, user)


async def h_get_lyrics(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    return await _core("get_lyrics", request, user)


_SYNC_LINE = re.compile(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\](.*)")


async def h_get_lyrics_by_song_id(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    """OpenSubsonic structured lyrics from LRCLIB (synced when available)."""
    song_id = (request.query_params.get("id") or "").strip()
    if not song_id:
        return {"lyricsList": {"structuredLyrics": []}}
    meta = await _services(request)["stream"].song_meta(song_id, user["user_id"])
    if not meta:
        return {"lyricsList": {"structuredLyrics": []}}
    artist = str(meta.get("artist") or "")
    title = str(meta.get("title") or "")
    if not artist or not title:
        return {"lyricsList": {"structuredLyrics": []}}
    http: httpx.AsyncClient = _services(request)["http"]
    try:
        response = await http.get(
            "https://lrclib.net/api/get",
            params={"artist_name": artist, "track_name": title},
            timeout=8.0,
        )
        if response.status_code != 200:
            return {"lyricsList": {"structuredLyrics": []}}
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return {"lyricsList": {"structuredLyrics": []}}
    synced = data.get("syncedLyrics") or ""
    plain = data.get("plainLyrics") or ""
    lines: list[dict[str, Any]] = []
    is_synced = False
    for raw in synced.splitlines():
        match = _SYNC_LINE.match(raw.strip())
        if match:
            minutes, seconds, fraction, text = match.groups()
            ms = int(minutes) * 60000 + int(seconds) * 1000 + int((fraction or "0").ljust(3, "0")[:3])
            lines.append({"start": ms, "value": text.strip()})
            is_synced = True
    if not lines and plain:
        lines = [{"value": line} for line in plain.splitlines() if line.strip()]
    if not lines:
        return {"lyricsList": {"structuredLyrics": []}}
    return {
        "lyricsList": {
            "structuredLyrics": [
                {
                    "displayArtist": artist,
                    "displayTitle": title,
                    "lang": data.get("lang") or "und",
                    "synced": is_synced,
                    "line": lines,
                }
            ]
        }
    }


async def h_stream(request: Request, user: dict[str, Any]) -> Response:
    params = request.query_params
    overrides: dict[str, Any] = {}
    max_bit_rate = _int(params.get("maxBitRate"), 0)
    # Clients like Symfonium advertise their cap; low caps select YouTube opus
    # instead of lossless so we honour the requested bandwidth.
    if 0 < max_bit_rate <= 160:
        overrides["maxBitRate"] = str(max_bit_rate)
    if params.get("timeOffset") and not params.get("time_offset"):
        overrides["time_offset"] = params.get("timeOffset")
    return await core.stream(_ParamsRequest(request, **overrides), user=user)


async def h_download(request: Request, user: dict[str, Any]) -> Response:
    return await core.download(_ParamsRequest(request), user=user)


async def h_get_cover_art(request: Request, user: dict[str, Any]) -> Response:
    cover_id = (request.query_params.get("id") or "").strip()
    encoded = cover_id.startswith(_COVER_PREFIX)
    url = decode_cover(cover_id) or (cover_id if cover_id.startswith("https://") else None)
    if not url:
        raise SubsonicError(70, "Cover not found")
    host = (urlsplit(url).hostname or "").lower()
    allowed = (
        encoded and any(host.endswith(suffix) for suffix in _COVER_CDN_SUFFIXES)
    ) or await streaming._host_allowed(url)
    if not allowed:
        raise SubsonicError(70, "Cover host not allowed")
    url = _resized_cover(url, _int(request.query_params.get("size"), 0) or None)
    http: httpx.AsyncClient = _services(request)["http"]
    upstream: httpx.Response | None = None
    for attempt in range(2):
        try:
            candidate = await http.get(url, timeout=10.0)
            if candidate.status_code == 200 and candidate.content:
                upstream = candidate
                break
        except httpx.HTTPError as exc:
            logger.debug("gateway cover fetch failed (attempt %d): %s", attempt + 1, exc)
    if upstream is None:
        raise SubsonicError(70, "Cover unavailable")
    content_type = upstream.headers.get("content-type", "image/jpeg").split(";")[0].strip()
    if not content_type.startswith("image/"):
        content_type = "image/jpeg"
    return Response(
        upstream.content,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def h_mv_media(request: Request, user: dict[str, Any]) -> Response:
    return await core.mv_media(_ParamsRequest(request), user=user)


# --- internet radio (web-app charts / mixes as continuous streams) ------------

_RADIO_CACHE: dict[str, tuple[float, list[str]]] = {}


async def _station_songs(request: Request, user: dict[str, Any], station_id: str) -> list[str]:
    cached = _RADIO_CACHE.get(station_id)
    if cached and time.monotonic() - cached[0] < 600:
        return cached[1]
    if station_id.startswith("vh-"):
        playlist = await _virtual_playlist(request, user, station_id)
        songs = (playlist or {}).get("entry") or []
    elif station_id.startswith("spotify-playlist-"):
        data = await _core("get_playlist", request, user, id=station_id)
        songs = (data.get("playlist") or {}).get("entry") or []
    else:
        raise SubsonicError(70, "Radio station not found")
    ids = [str(item["id"]) for item in songs if isinstance(item, dict) and item.get("id")]
    if ids:
        _RADIO_CACHE[station_id] = (time.monotonic(), ids)
    return ids


async def h_get_internet_radio_stations(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    """Expose the web app's charts, mixes and radios to clients with a Radio tab."""
    base = settings.public_base_url or str(request.base_url).rstrip("/")
    auth = {
        key: request.query_params.get(key)
        for key in ("apiKey", "u", "p", "t", "s", "v", "c")
        if request.query_params.get(key)
    }
    auth_qs = urlencode(auth)

    def station(playlist_id: str, name: str) -> dict[str, Any]:
        return {
            "id": playlist_id,
            "name": name,
            "streamUrl": f"{base}/subsonic/rest/radio/{playlist_id}?{auth_qs}",
            "homePageUrl": "",
        }

    stations = [station(pid, f"{title} (Radio)") for pid, (title, _, _) in _VIRTUAL_CHARTS.items()]
    stations.append(station("vh-discover-weekly", "Discover Weekly (Radio)"))

    async def safe(name: str, fn: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
        try:
            return await asyncio.wait_for(fn(), timeout=8.0)
        except Exception as exc:  # noqa: BLE001 - one slow shelf never blocks Radio
            logger.debug("gateway radio shelf %s failed: %s", name, exc)
            return None

    services = _services(request)
    uid = user["user_id"]
    mixes, radios = await asyncio.gather(
        safe("mixes", lambda: recommend.daily_mixes(services, uid)),
        safe("radios", lambda: core.for_you_radios(_ParamsRequest(request), user=user)),
    )
    if isinstance(mixes, dict):
        for card in mixes.get("mix") or []:
            stations.append(station(f"vh-daily-mix-{card['index']}", f"{card.get('name') or 'Daily Mix'} (Radio)"))
    if isinstance(radios, dict):
        for item in radios.get("playlist") or []:
            if item.get("id"):
                stations.append(station(item["id"], f"{item['name']} (Radio)"))
    return {"internetRadioStations": {"radioStation": stations}}


async def h_radio_stream(request: Request, user: dict[str, Any], station_id: str) -> Response:
    song_ids = await _station_songs(request, user, station_id)
    if not song_ids:
        raise SubsonicError(70, "Radio station unavailable")
    services = _services(request)
    uid = user["user_id"]

    async def body() -> AsyncIterator[bytes]:
        index = 0
        failures = 0
        limit = len(song_ids) * 3
        while index < limit and failures < limit:
            song_id = song_ids[index % len(song_ids)]
            index += 1
            try:
                response = await services["stream"].stream(song_id, None, uid, fast_start=True)
                try:
                    async for chunk in response.body_iterator:
                        yield chunk
                finally:
                    await response.close()
                failures = 0
            except Exception as exc:  # noqa: BLE001 - skip a dead track and keep playing
                logger.debug("gateway radio track %s failed: %s", song_id, exc)
                failures += 1

    return StreamingResponse(
        body(),
        media_type="audio/flac",
        headers={"Cache-Control": "no-store", "Accept-Ranges": "none"},
    )


_AUDIO_ENDPOINTS = {
    "search", "search2", "search3", "getAlbum", "getSong", "getMusicDirectory",
    "getAlbumList", "getAlbumList2", "getStarred", "getStarred2", "getTopSongs",
    "getRandomSongs", "getSimilarSongs", "getSimilarSongs2", "getRecentlyPlayedSongs",
    "getSongsByGenre", "getPlaylist", "getPlaylists", "getPlayQueue", "getArtistInfo",
    "getArtistInfo2",
}

_HANDLERS: dict[str, Callable[[Request, dict[str, Any]], Coroutine[Any, Any, Response | dict[str, Any]]]] = {
    "ping": h_ping,
    "getOpenSubsonicExtensions": h_get_open_subsonic_extensions,
    "getLicense": h_get_license,
    "getUser": h_get_user,
    "getMusicFolders": h_get_music_folders,
    "getIndexes": h_get_indexes,
    "getArtists": h_get_artists,
    "getMusicDirectory": h_get_music_directory,
    "getArtist": h_get_artist,
    "getAlbum": h_get_album,
    "getSong": h_get_song,
    "getArtistInfo": h_get_artist_info,
    "getArtistInfo2": h_get_artist_info,
    "getAlbumInfo": h_get_album_info,
    "getAlbumInfo2": h_get_album_info,
    "search": h_search_legacy,
    "search2": h_search_legacy,
    "search3": h_search3,
    "getAlbumList": h_get_album_list,
    "getAlbumList2": h_get_album_list2,
    "getStarred": h_get_starred,
    "getStarred2": h_get_starred2,
    "getTopSongs": h_get_top_songs,
    "getRandomSongs": h_get_random_songs,
    "getSimilarSongs": h_get_similar_songs,
    "getSimilarSongs2": h_get_similar_songs,
    "getRecentlyPlayedSongs": h_get_recently_played,
    "getGenres": h_get_genres,
    "getSongsByGenre": h_get_songs_by_genre,
    "getPlaylists": h_get_playlists,
    "getPlaylist": h_get_playlist,
    "createPlaylist": h_create_playlist,
    "updatePlaylist": h_update_playlist,
    "deletePlaylist": h_delete_playlist,
    "star": h_star,
    "unstar": h_unstar,
    "getPlayQueue": h_get_play_queue,
    "savePlayQueue": h_save_play_queue,
    "scrobble": h_scrobble,
    "getNowPlaying": h_get_now_playing,
    "getScanStatus": h_get_scan_status,
    "startScan": h_start_scan,
    "getInternetRadioStations": h_get_internet_radio_stations,
    "getLyrics": h_get_lyrics,
    "getLyricsBySongId": h_get_lyrics_by_song_id,
    "stream": h_stream,
    "download": h_download,
    "getCoverArt": h_get_cover_art,
    "mv/media": h_mv_media,
}


@router.api_route("/{endpoint:path}", methods=["GET", "POST"])
@router.api_route("/rest/{endpoint:path}", methods=["GET", "POST"])
async def dispatch(endpoint: str, request: Request) -> Response:
    name = endpoint[:-5] if endpoint.endswith(".view") else endpoint
    # getOpenSubsonicExtensions is the one endpoint OpenSubsonic requires to be public.
    user: dict[str, Any] = (
        {} if name == "getOpenSubsonicExtensions" else await current_user(request)
    )
    if name.startswith("radio/"):
        try:
            return _finalize(await h_radio_stream(request, user, name[6:]), request)
        except SubsonicError as exc:
            return _error(exc, request)
    handler = _HANDLERS.get(name)
    if handler is None:
        return _error(SubsonicError(0, f"Unknown method: {name}"), request)
    try:
        audio_info = await _audio_info() if name in _AUDIO_ENDPOINTS else None
        return _finalize(await handler(request, user), request, audio_info)
    except SubsonicError as exc:
        return _error(exc, request)
