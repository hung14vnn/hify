"""Async adapter around SpotAPI's unauthenticated public catalog API.

SpotAPI 2.x is async and returns snake_case dataclasses; the rest of the
application speaks Spotify Web API-shaped dicts. This module keeps that
boundary in one place: it shares one ``Catalogue`` (and its query client) and
converts every model back to the Pathfinder-flavoured dicts the mappers expect.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from contextlib import aclosing
from enum import Enum
from typing import Any

from spotapi import Catalogue
from spotapi.operations import Operations

logger = logging.getLogger(__name__)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _camel_key(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def _plain(value: Any) -> Any:
    """Convert a SpotAPI model into the camelCase Pathfinder dict shape."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            _camel_key(field.name): _plain(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Mapping):
        return []
    raw = value.get("items") or []
    return [_mapping(item) for item in raw if isinstance(item, Mapping)]


def _id_from_uri(value: Any) -> str:
    text = str(value or "").strip()
    if ":" in text:
        return text.rsplit(":", 1)[-1]
    if "/" in text:
        return text.rstrip("/").rsplit("/", 1)[-1]
    return text


def _spotify_id(item: Mapping[str, Any], kind: str) -> str:
    return _id_from_uri(item.get("id") or item.get("uri") or item.get("link"))


def _unwrap_data(value: Any) -> dict[str, Any]:
    """Unwrap a Pathfinder search item or a playlist-style track wrapper."""
    current = _mapping(value)
    for key in ("item", "track", "album", "artist"):
        nested = current.get(key)
        if isinstance(nested, Mapping):
            current = _mapping(nested)
    if isinstance(current.get("data"), Mapping):
        current = _mapping(current["data"])
    return current


def _artist_items(value: Any) -> list[dict[str, Any]]:
    container = _mapping(value)
    result: list[dict[str, Any]] = []
    for raw in _items(container):
        item = _unwrap_data(raw)
        profile = _mapping(item.get("profile"))
        name = profile.get("name") or item.get("name") or ""
        artist_id = _spotify_id(item, "artist")
        if name or artist_id:
            result.append(
                {
                    "id": artist_id,
                    "name": str(name),
                    "external_urls": (
                        {"spotify": f"https://open.spotify.com/artist/{artist_id}"}
                        if artist_id
                        else {}
                    ),
                }
            )
    return result


def _images(value: Any) -> list[dict[str, Any]]:
    container = _mapping(value)
    if isinstance(container.get("items"), list):
        for item in container["items"]:
            images = _images(item)
            if images:
                return images
    sources = container.get("sources")
    if not isinstance(sources, list):
        nested = _mapping(container.get("image"))
        nested_data = _mapping(nested.get("data")) or _mapping(container.get("data"))
        sources = nested_data.get("sources")
    if not isinstance(sources, list):
        return []
    return [
        {
            "url": str(source.get("url")),
            "width": source.get("width") or source.get("maxWidth"),
            "height": source.get("height") or source.get("maxHeight"),
        }
        for source in sources
        if isinstance(source, Mapping) and source.get("url")
    ]


def _release_date(item: Mapping[str, Any]) -> str | None:
    date = _mapping(item.get("date") or item.get("releaseDate"))
    value = date.get("isoString") or date.get("isoDate") or date.get("date")
    if value:
        return str(value).split("T", 1)[0]
    year = date.get("year")
    month = date.get("month")
    day = date.get("day")
    if year:
        if month and day:
            return f"{year}-{int(month):02d}-{int(day):02d}"
        return str(year)
    value = item.get("release_date")
    return str(value) if value else None


def _duration_ms(item: Mapping[str, Any]) -> int | None:
    """Read duration across Pathfinder's track response variants."""
    candidates = (
        item.get("duration"),
        item.get("trackDuration"),
        item.get("duration_ms"),
        item.get("durationMs"),
        item.get("length"),
    )
    for candidate in candidates:
        if isinstance(candidate, Mapping):
            candidate = (
                candidate.get("totalMilliseconds")
                or candidate.get("milliseconds")
                or candidate.get("ms")
                or candidate.get("durationMs")
            )
        if candidate is None or candidate == "":
            continue
        try:
            return int(float(candidate))
        except (TypeError, ValueError):
            continue
    return None


def _external_ids(item: Mapping[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for entry in _items(item.get("externalIds") or item.get("external_ids")):
        key = str(entry.get("type") or "").lower()
        value = str(entry.get("value") or "").strip()
        if key and value:
            result[key] = value
    return result


def _track_item(value: Any, parent_album: dict[str, Any] | None = None) -> dict[str, Any]:
    item = _unwrap_data(value)
    album = _mapping(item.get("albumOfTrack") or item.get("album"))
    artists = _artist_items(item.get("artists"))
    if not artists:
        artists = _artist_items(item.get("firstArtist")) + _artist_items(item.get("otherArtists"))
    if not artists:
        artists = _artist_items(album.get("artists"))
    if not artists and parent_album:
        artists = _artist_items(parent_album.get("artists"))

    duration_ms = _duration_ms(item)
    if parent_album and (not album or not (album.get("coverArt") or album.get("images"))):
        album_item = parent_album
    else:
        album_id = _spotify_id(album, "album")
        album_date = _release_date(album)
        album_item = {
            "id": album_id,
            "name": album.get("name", ""),
            "artists": _artist_items(album.get("artists")) or artists,
            "images": _images(album.get("coverArt")),
            "release_date": album_date,
            "album_type": str(album.get("type") or album.get("albumType") or "album").lower(),
            "external_urls": (
                {"spotify": f"https://open.spotify.com/album/{album_id}"} if album_id else {}
            ),
        }
    track_id = _spotify_id(item, "track")
    return {
        "id": track_id,
        "name": item.get("name", ""),
        "artists": artists,
        "album": album_item,
        "duration_ms": int(duration_ms) if duration_ms is not None else None,
        "disc_number": int(item.get("discNumber") or 1),
        "track_number": int(item.get("trackNumber") or 0) or None,
        "explicit": str(_mapping(item.get("contentRating")).get("label", "")).upper()
        == "EXPLICIT",
        "external_ids": _external_ids(item),
        "external_urls": (
            {"spotify": f"https://open.spotify.com/track/{track_id}"} if track_id else {}
        ),
        "preview_url": None,
    }


def _album_item(value: Any, track_values: list[Any] | None = None) -> dict[str, Any]:
    item = _unwrap_data(value)
    album_id = _spotify_id(item, "album")
    album_images = _images(item.get("coverArt"))
    album_artists = _artist_items(item.get("artists"))
    album_date = _release_date(item)
    album_item = {
        "id": album_id,
        "name": item.get("name", ""),
        "artists": album_artists,
        "images": album_images,
        "release_date": album_date,
        "album_type": str(item.get("type") or item.get("albumType") or "album").lower(),
        "external_urls": (
            {"spotify": f"https://open.spotify.com/album/{album_id}"} if album_id else {}
        ),
    }
    tracks_data = _mapping(item.get("tracksV2") or item.get("tracks"))
    raw_tracks = track_values if track_values is not None else _items(tracks_data)
    tracks = [_track_item(track, parent_album=album_item) for track in raw_tracks]
    return {
        "id": album_id,
        "name": item.get("name", ""),
        "album_type": str(item.get("type") or item.get("albumType") or "album").lower(),
        "release_date": album_date,
        "images": album_images,
        "artists": album_artists,
        "tracks": {
            "items": tracks,
            "total": int(tracks_data.get("totalCount") or len(tracks)),
            "next": None,
        },
        "total_tracks": int(tracks_data.get("totalCount") or len(tracks)),
        "label": item.get("label"),
        "external_ids": _external_ids(item),
        "external_urls": (
            {"spotify": f"https://open.spotify.com/album/{album_id}"} if album_id else {}
        ),
    }


def _search_items(raw: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    search = _mapping(_mapping(raw.get("data")).get("searchV2"))
    key = {"tracks": "tracksV2", "artists": "artists", "albums": "albumsV2", "playlists": "playlists"}[kind]
    return _items(search.get(key))


def _search_raw(
    tracks: list[Any] | None = None,
    artists: list[Any] | None = None,
    albums: list[Any] | None = None,
    playlists: list[Any] | None = None,
) -> dict[str, Any]:
    """Wrap model lists in the Pathfinder ``searchV2`` envelope the mappers read."""
    search: dict[str, Any] = {}
    if tracks is not None:
        search["tracksV2"] = {"items": tracks}
    if artists is not None:
        search["artists"] = {"items": artists}
    if albums is not None:
        search["albumsV2"] = {"items": albums}
    if playlists is not None:
        search["playlists"] = {"items": playlists}
    return {"data": {"searchV2": search}}


async def _collect(pages: Any, wanted: int) -> list[Any]:
    """Pull model pages until ``wanted`` items are buffered (or the stream ends)."""
    collected: list[Any] = []
    async with aclosing(pages) as stream:
        async for block in stream:
            collected.extend(block)
            if len(collected) >= wanted:
                break
    return collected


class SpotApiClient:
    """Expose the subset of the Spotify catalog used by the routes.

    One ``Catalogue`` is kept open for the process so its query client and
    GraphQL hashes stay warm, matching the old shared-instance behaviour.
    """

    def __init__(self) -> None:
        self._catalogue: Catalogue | None = None
        self._open_lock: asyncio.Lock | None = None

    async def _cat(self) -> Catalogue:
        if self._catalogue is not None:
            return self._catalogue
        if self._open_lock is None:
            self._open_lock = asyncio.Lock()
        async with self._open_lock:
            if self._catalogue is None:
                catalogue = Catalogue()
                await catalogue.__aenter__()
                self._catalogue = catalogue
        return self._catalogue

    async def close(self) -> None:
        catalogue, self._catalogue = self._catalogue, None
        if catalogue is not None:
            await catalogue.close()

    @staticmethod
    def _artists_from_raw(raw: dict[str, Any]) -> list[dict[str, Any]]:
        items = [_unwrap_data(item) for item in _search_items(raw, "artists")]
        return [
            {
                "id": _spotify_id(item, "artist"),
                "name": _mapping(item.get("profile")).get("name") or item.get("name", ""),
                "images": _images(_mapping(item.get("visuals")).get("avatarImage")),
                "genres": [
                    str(g.get("name")) for g in _items(item.get("genres")) if g.get("name")
                ],
                "popularity": 0,
                "external_urls": {
                    "spotify": f"https://open.spotify.com/artist/{_spotify_id(item, 'artist')}"
                },
            }
            for item in items
            if _spotify_id(item, "artist")
        ]

    async def search_all(
        self, query: str, limit: int = 20
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Artists, albums, tracks and playlists for one query in a single upstream request."""
        cat = await self._cat()
        results = await cat.search(
            query,
            types=("track", "artist", "album", "playlist"),
            limit=max(1, min(limit, 100)),
        )
        raw = _search_raw(
            tracks=[_plain(item) for item in results.tracks],
            artists=[_plain(item) for item in results.artists],
            albums=[_plain(item) for item in results.albums],
            playlists=[_plain(item) for item in results.playlists],
        )
        artists = self._artists_from_raw(raw)[:limit]
        tracks = [_track_item(item) for item in _search_items(raw, "tracks")][:limit]
        albums = self._albums_from_raw(raw)[:limit]
        playlists = []
        for item in _search_items(raw, "playlists")[:limit]:
            p = _unwrap_data(item)
            pid = _spotify_id(p, "playlist")
            if pid:
                playlists.append({
                    "id": pid,
                    "name": p.get("name", "Spotify Playlist"),
                    "description": p.get("description", ""),
                    "images": _images(p.get("images") or p.get("coverArt") or p.get("visuals")),
                    "owner": _mapping(_mapping(p.get("ownerV2")).get("data")).get("name", "Spotify"),
                })
        return artists, albums, tracks, playlists

    @staticmethod
    def _albums_from_raw(raw: dict[str, Any]) -> list[dict[str, Any]]:
        direct = [_unwrap_data(item) for item in _search_items(raw, "albums")]
        result = [_album_item(item) for item in direct]
        if not result:
            # Some Pathfinder revisions omit albumsV2 from searchDesktop. Track
            # results still carry albumOfTrack, which is a useful public fallback.
            seen: set[str] = set()
            for item in _search_items(raw, "tracks"):
                track = _track_item(item)
                album = track.get("album") or {}
                album_id = album.get("id")
                if album_id and album_id not in seen:
                    seen.add(album_id)
                    result.append(album)
        return result

    async def search_tracks(
        self, query: str, limit: int = 10, offset: int = 0, market: str = "VN"
    ) -> tuple[list[dict[str, Any]], bool]:
        cat = await self._cat()
        page = max(10, min(offset + limit + 1, 100))
        models = await _collect(cat.search_tracks(query, limit=page), offset + limit + 1)
        items = [_track_item(_plain(item)) for item in models]
        return items[offset:offset + limit], len(models) > offset + limit

    async def search_artists(
        self, query: str, limit: int = 10, offset: int = 0
    ) -> tuple[list[dict[str, Any]], bool]:
        cat = await self._cat()
        page = max(10, min(offset + limit + 1, 100))
        models = await _collect(cat.search_artists(query, limit=page), offset + limit + 1)
        raw = _search_raw(artists=[_plain(item) for item in models])
        result = self._artists_from_raw(raw)
        return result[offset:offset + limit], len(models) > offset + limit

    async def search_albums(
        self, query: str, limit: int = 10, offset: int = 0, market: str = "VN"
    ) -> tuple[list[dict[str, Any]], bool]:
        cat = await self._cat()
        page = max(10, min(offset + limit + 1, 100))
        models = await _collect(cat.search_albums(query, limit=page), offset + limit + 1)
        raw = _search_raw(albums=[_plain(item) for item in models])
        result = self._albums_from_raw(raw)
        return result[offset:offset + limit], len(models) > offset + limit

    async def get_track(self, track_id: str) -> dict[str, Any]:
        cat = await self._cat()
        return _track_item(_plain(await cat.get_track(track_id)))

    async def get_playlist(self, playlist_id: str) -> dict[str, Any]:
        cat = await self._cat()
        try:
            metadata = _plain(await cat.get_playlist(playlist_id))
        except Exception as exc:  # noqa: BLE001 - spotapi's decoder is not total
            logger.warning("spotapi playlist decode failed for %s: %s", playlist_id, exc)
            raw = await cat.get_resource(playlist_id, Operations.FETCH_PLAYLIST_METADATA, None)
            payload = _mapping(_mapping(raw).get("data")) or _mapping(raw)
            metadata = _mapping(payload.get("playlistV2"))
        if not metadata:
            raise ValueError("Spotify playlist is empty or unavailable")
        tracks: list[dict[str, Any]] = []
        try:
            async with aclosing(cat.get_playlist_tracks(playlist_id, limit=100)) as pages:
                async for page in pages:
                    tracks.extend(_track_item(_plain(item)) for item in page)
        except Exception as exc:  # noqa: BLE001 - keep the pages that decoded
            logger.warning("spotapi playlist tracks failed for %s: %s", playlist_id, exc)
        return {
            "id": playlist_id,
            "name": metadata.get("name") or "Spotify Playlist",
            "description": metadata.get("description") or "",
            "images": _images(metadata.get("images") or metadata.get("coverArt")),
            "tracks": {"total": len(tracks)},
            "_tracks": tracks,
        }

    async def get_playlist_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        playlist = await self.get_playlist(playlist_id)
        return playlist.pop("_tracks", [])

    async def _raw_artist(self, artist_id: str) -> dict[str, Any]:
        """Spotify's artistUnion without spotapi's typed decoding.

        The 2.x decoder rejects some real biographies (``profile.biography``
        unions), which would fail the whole artist page; the raw payload still
        carries name, images and so on.
        """
        cat = await self._cat()
        uri = artist_id if ":" in artist_id else f"spotify:artist:{artist_id}"
        raw = await cat.queries.query(
            Operations.QUERY_ARTIST_OVERVIEW.value,
            {"uri": uri, "locale": "", "preReleaseV2": False, "includeMusicVideoPreviews": False},
        )
        payload = _mapping(_mapping(raw).get("data")) or _mapping(raw)
        return _mapping(payload.get("artistUnion"))

    async def get_artist(self, artist_id: str) -> dict[str, Any]:
        cat = await self._cat()
        try:
            item = _plain(await cat.get_artist(artist_id))
        except Exception as exc:  # noqa: BLE001 - spotapi's decoder is not total
            logger.warning("spotapi artist decode failed for %s: %s", artist_id, exc)
            item = await self._raw_artist(artist_id)
        artist = {
            "id": _spotify_id(item, "artist"),
            "name": _mapping(item.get("profile")).get("name") or item.get("name", ""),
            "images": _images(_mapping(item.get("visuals")).get("avatarImage"))
            or _images(item.get("headerImage")),
            "genres": [str(g.get("name")) for g in _items(item.get("genres")) if g.get("name")],
            "popularity": 0,
        }
        artist["external_urls"] = {
            "spotify": f"https://open.spotify.com/artist/{artist['id']}"
        }
        return artist

    async def get_artist_albums(
        self,
        artist_id: str,
        limit: int = 10,
        offset: int = 0,
        market: str = "VN",
    ) -> tuple[list[dict[str, Any]], bool, int | None]:
        cat = await self._cat()
        page = max(10, min(offset + limit + 1, 50))
        try:
            models = await _collect(
                cat.get_artist_releases(artist_id, kind="all", limit=page), offset + limit + 1
            )
        except Exception as exc:  # noqa: BLE001 - an artist page without albums still opens
            logger.warning("spotapi releases decode failed for %s: %s", artist_id, exc)
            models = []
        artist_name = ""
        if models:
            try:
                profile = _plain(await cat.get_artist(artist_id)).get("profile")
            except Exception:  # noqa: BLE001 - fall back to the raw artist payload
                profile = (await self._raw_artist(artist_id)).get("profile")
            artist_name = str(_mapping(profile).get("name") or "")
        result: list[dict[str, Any]] = []
        for release in models[offset:offset + limit]:
            parsed = _album_item(_plain(release))
            if not parsed.get("artists") and artist_name:
                parsed["artists"] = [{"id": artist_id, "name": artist_name}]
            result.append(parsed)
        return result, len(models) > offset + limit, None

    async def get_album(self, album_id: str, market: str = "VN") -> dict[str, Any]:
        cat = await self._cat()
        try:
            union = _plain(await cat.get_album(album_id))
        except Exception as exc:  # noqa: BLE001 - spotapi's decoder is not total
            logger.warning("spotapi album decode failed for %s: %s", album_id, exc)
            raw = await cat.get_resource(album_id, Operations.GET_ALBUM, None)
            payload = _mapping(_mapping(raw).get("data")) or _mapping(raw)
            union = _mapping(payload.get("albumUnion"))
        try:
            tracks: list[Any] = []
            async with aclosing(cat.get_album_tracks(album_id, limit=50)) as pages:
                async for page in pages:
                    tracks.extend(page)
            track_values = [_plain(item) for item in tracks]
        except Exception as exc:  # noqa: BLE001 - the album's first page still shows
            logger.warning("spotapi album tracks failed for %s: %s", album_id, exc)
            track_values = _items(_mapping(union.get("tracksV2")))
        return _album_item(union, track_values)
