from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import re
import time
from html import unescape
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

import db
import recommend
from providers import PlaybackRecording
from auth import current_user
from errors import SubsonicError
from models import album_from_spotify, artist_from_spotify, song_from_spotify, song_from_yt
from providers.meta import remember_library_songs
from providers.spotapi_client import SpotApiClient
from providers.ytmusic_stream_service import YTMusicStreamService

logger = logging.getLogger(__name__)
router = APIRouter()


def _ok(**payload: Any) -> JSONResponse:
    return JSONResponse(
        {"subsonic-response": {"status": "ok", "version": "1.16.1", **payload}}
    )


def _truthy(value: Any) -> bool:
    return str(value or "").lower() in {"true", "1", "yes"}


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _services(request: Request) -> dict[str, Any]:
    return request.app.state.services


@router.get("/ping")
async def ping(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(type="hify", serverVersion="1.0.0", openSubsonic=True)


@router.get("/getUser")
async def get_user(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(
        user={
            "username": user["username"],
            "email": user["email"],
            "scrobblingEnabled": False,
            "adminRole": user["role"] == "admin",
            "settingsRole": False,
            "downloadRole": True,
            "uploadRole": False,
            "playlistRole": True,
            "coverArtRole": False,
            "commentRole": False,
            "podcastRole": False,
            "streamRole": True,
            "jukeboxRole": False,
            "shareRole": False,
        }
    )


async def _library_songs(user: dict[str, Any]) -> list[dict[str, Any]]:
    """Songs this user has saved, playlisted or played, for Subsonic clients."""
    uid = user.get("user_id")
    if not uid:
        return []
    songs: dict[str, dict[str, Any]] = {}
    for song in await db.list_stars("song", uid):
        if song.get("id"):
            songs[song["id"]] = song
    for playlist in await db.playlists_for(uid):
        for item in playlist.get("entry", []):
            if item.get("id"):
                songs.setdefault(item["id"], item)
    for song in await db.history_list(uid, 2000, 0):
        if song.get("id"):
            songs.setdefault(song["id"], song)
    return list(songs.values())


@router.get("/getSong")
async def get_song(request: Request, user=Depends(current_user)) -> JSONResponse:
    song_id = (request.query_params.get("id") or "").strip()
    if not song_id:
        raise SubsonicError(70, "Song not found")
    for song in await _library_songs(user):
        if song.get("id") == song_id:
            return _ok(song=song)
    raise SubsonicError(70, "Song not found")


@router.get("/search3")
async def search3(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    query = (request.query_params.get("query") or "").strip()
    source = request.query_params.get("source") or "spotify"
    song_count = _int(request.query_params.get("songCount"), 20)
    artist_count = _int(request.query_params.get("artistCount"), 8)
    album_count = _int(request.query_params.get("albumCount"), 10)
    playlist_count = _int(request.query_params.get("playlistCount"), 0)
    song_offset = _int(request.query_params.get("songOffset"), 0)
    if not query:
        songs = await _library_songs(user)
        return _ok(searchResult3={"song": songs[song_offset:song_offset + max(song_count, 0)]})
    if source == "youtube":
        count = max(0, min(song_count, 50))
        offset = max(0, min(song_offset, 200))
        if not count:
            return _ok(searchResult3={"song": []})
        videos = await services["ytmusic"].search_videos(query, limit=count + offset)
        songs = [song_from_yt({
            "videoId": item["id"],
            "title": item["title"],
            "artists": [{"name": item["channel"]}],
            "duration_seconds": item.get("duration"),
            "thumbnails": item.get("thumbnails"),
        }, video=True) for item in videos[offset:offset + count]]
        return _ok(searchResult3={"song": songs})
    if source == "ytmusic":
        tracks = await services["ytmusic"].search_tracks(query, limit=song_count)
        songs = [song_from_yt(item) for item in tracks]
        return _ok(searchResult3={"song": songs})
    spotify: SpotApiClient = services["spotify"]
    limit = max(song_count + song_offset, artist_count, album_count, playlist_count, 10)
    artists, albums, tracks, playlists = await spotify.search_all(query, limit=limit)
    if song_offset:
        tracks, _ = await spotify.search_tracks(query, limit=song_count, offset=song_offset)
    result: dict[str, Any] = {
        "artist": [artist_from_spotify(item) for item in artists[:artist_count]],
        "album": [album_from_spotify(item) for item in albums[:album_count]],
        "song": [song_from_spotify(item) for item in tracks[:song_count]],
    }
    if playlist_count > 0:
        result["playlist"] = [_spotify_search_playlist_json(item) for item in playlists[:playlist_count]]
    return _ok(searchResult3=result)


@router.get("/searchSpotifyTracks")
async def search_spotify_tracks(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    query = (request.query_params.get("query") or "").strip()
    count = _int(request.query_params.get("count"), 8)
    if not query:
        return _ok(spotifyTracks={"track": []})
    tracks, _ = await services["spotify"].search_tracks(query, limit=count)
    matches = []
    for track in tracks:
        album = track.get("album") or {}
        images = album.get("images") or []
        matches.append(
            {
                "id": track.get("id"),
                "title": track.get("name"),
                "artist": ", ".join(
                    str(item.get("name")) for item in track.get("artists") or [] if item.get("name")
                ),
                "album": album.get("name") or "",
                "coverUrl": images[0].get("url") if images else None,
                "duration": round((track.get("duration_ms") or 0) / 1000) or None,
            }
        )
    return _ok(spotifyTracks={"track": matches})


@router.get("/stream")
async def stream(request: Request, user=Depends(current_user)):
    services = _services(request)
    song_id = request.query_params.get("id") or ""
    if not song_id:
        raise SubsonicError(70, "Song not found")
    range_header = request.headers.get("range") or request.headers.get("Range")
    user_agent = request.headers.get("user-agent") or request.headers.get("User-Agent")
    format_param = request.query_params.get("format")
    time_offset = (
        request.query_params.get("timeOffset")
        or request.query_params.get("offset")
        or request.query_params.get("time_offset")
    )
    offset_s: float | None = None
    if time_offset:
        try:
            offset_s = max(0.0, float(time_offset))
        except (ValueError, TypeError):
            offset_s = None
    token = request.query_params.get("mixToken") or ""
    recording = None
    if request.query_params.get("autoMix") == "1" and not offset_s and re.fullmatch(r"[\w-]{1,96}", token, re.ASCII):
        recording = PlaybackRecording()
    if song_id.startswith("kr-"):
        return await services["karaoke"].stream_karaoke(song_id, range_header)
    # Standard OpenSubsonic clients advertise a bandwidth cap via maxBitRate.
    # A low cap selects the lighter YouTube source instead of the lossless one.
    max_bit_rate = _int(request.query_params.get("maxBitRate"), 0)
    quality_override = db.YT_ONLY_QUALITY if 0 < max_bit_rate <= 160 else None
    response = await services["stream"].stream(
        song_id,
        range_header,
        user["user_id"],
        time_offset=offset_s,
        user_agent=user_agent,
        format=format_param,
        recording=recording,
        quality_override=quality_override,
        fast_start=request.query_params.get("fast") == "1",
        max_bit_rate=max_bit_rate or None,
    )
    if recording is not None:
        services["auto_mix"].observe(user["user_id"], song_id, token, recording, response, range_header)
    return response


@router.get("/mv/media/{song_id}/{height}/{kind}")
async def mv_media(song_id: str, height: int, kind: str, request: Request, user=Depends(current_user)):
    return await _services(request)["video"].media_stream(
        song_id, height, kind, request.headers.get("range")
    )


@router.get("/getAutoMixInfo")
async def get_auto_mix_info(request: Request, user=Depends(current_user)) -> JSONResponse:
    song_id = request.query_params.get("id") or ""
    token = request.query_params.get("mixToken") or ""
    info = await _services(request)["auto_mix"].info(user["user_id"], song_id, token)
    return _ok(autoMixInfo=info)


@router.get("/getKaraoke")
async def get_karaoke(request: Request, user=Depends(current_user)) -> JSONResponse:
    q = request.query_params
    song_id = q.get("id") or ""
    if not song_id:
        raise SubsonicError(70, "Song not found")
    karaoke = await _services(request)["karaoke"].get_karaoke(
        song_id,
        user["user_id"],
        session_id=q.get("session") or None,
        title=q.get("title") or None,
        artist=q.get("artist") or None,
        duration=_int(q.get("duration"), 0) or None,
        cover_art=q.get("coverArt") or None,
    )
    return _ok(karaoke=karaoke)


@router.get("/releaseKaraoke")
async def release_karaoke(request: Request, user=Depends(current_user)) -> JSONResponse:
    session_id = request.query_params.get("sessionId") or ""
    if session_id:
        _services(request)["karaoke"].release(session_id)
    return _ok()


@router.get("/download")
async def download(request: Request, user=Depends(current_user)):
    services = _services(request)
    song_id = request.query_params.get("id") or ""
    if not song_id:
        raise SubsonicError(70, "Song not found")
    range_header = request.headers.get("range") or request.headers.get("Range")
    user_agent = request.headers.get("user-agent") or request.headers.get("User-Agent")
    format_param = request.query_params.get("format")
    lossless = str(request.query_params.get("lossless") or "").lower() in {"1", "true", "yes"}
    return await services["stream"].download(
        song_id,
        range_header,
        lossless=lossless,
        user_id=user["user_id"],
        user_agent=user_agent,
        format=format_param,
    )


@router.get("/getCoverArt")
async def cover_art(request: Request, user=Depends(current_user)) -> JSONResponse:
    # Every remote song carries a full cover URL in `coverArt`, so the player never
    # reaches this endpoint. Keep it explicit instead of serving local files.
    raise SubsonicError(70, "Cover not found")


@router.get("/getLyrics")
async def get_lyrics(request: Request, user=Depends(current_user)) -> JSONResponse:
    artist = (request.query_params.get("artist") or "").strip()
    title = (request.query_params.get("title") or "").strip()
    if not artist or not title:
        return _ok()
    http: httpx.AsyncClient = _services(request)["http"]
    try:
        response = await http.get(
            "https://lrclib.net/api/get",
            params={"artist_name": artist, "track_name": title},
            timeout=8.0,
        )
        if response.status_code == 200:
            data = response.json()
            value = data.get("plainLyrics") or data.get("lyrics") or ""
            if value:
                return _ok(lyrics={"value": value})
    except (httpx.HTTPError, ValueError):
        pass
    return _ok()


# --- likes ------------------------------------------------------------------


async def _fetch_payload(services: dict[str, Any], kind: str, item_id: str, user_id: str) -> dict[str, Any] | None:
    if kind == "song":
        return await services["stream"].song_meta(item_id, user_id)
    if kind == "artist" and item_id.startswith("sa-"):
        artist = await services["spotify"].get_artist(item_id[3:])
        return artist_from_spotify(artist)
    if kind == "album" and item_id.startswith("sl-"):
        album = await services["spotify"].get_album(item_id[3:])
        return album_from_spotify(album)
    return None


@router.get("/star")
async def star(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    pairs = [
        ("song", request.query_params.getlist("id")),
        ("artist", request.query_params.getlist("artistId")),
        ("album", request.query_params.getlist("albumId")),
    ]
    for kind, ids in pairs:
        for item_id in ids:
            if not item_id:
                continue
            payload = await _fetch_payload(services, kind, item_id, user["user_id"])
            if payload is not None:
                await db.upsert_star(kind, user["user_id"], item_id, payload)
    return _ok()


@router.get("/unstar")
async def unstar(request: Request, user=Depends(current_user)) -> JSONResponse:
    pairs = [
        ("song", request.query_params.getlist("id")),
        ("artist", request.query_params.getlist("artistId")),
        ("album", request.query_params.getlist("albumId")),
    ]
    for kind, ids in pairs:
        for item_id in ids:
            if item_id:
                await db.delete_star(kind, user["user_id"], item_id)
    return _ok()


@router.get("/getStarred2")
async def get_starred2(request: Request, user=Depends(current_user)) -> JSONResponse:
    uid = user["user_id"]
    songs = await db.list_stars("song", uid)
    remember_library_songs(uid, songs)
    return _ok(
        starred2={
            "artist": await db.list_stars("artist", uid),
            "album": await db.list_stars("album", uid),
            "song": songs,
        }
    )


# --- catalog pages ----------------------------------------------------------


@router.get("/getArtists")
async def get_artists(request: Request, user=Depends(current_user)) -> JSONResponse:
    artists = await db.list_stars("artist", user["user_id"])
    buckets: dict[str, list[dict[str, Any]]] = {}
    for artist in artists:
        name = str(artist.get("name") or "")
        letter = name[:1].upper() if name else "#"
        buckets.setdefault(letter, []).append(artist)
    index = [{"name": key, "artist": buckets[key]} for key in sorted(buckets)]
    return _ok(artists={"ignoredArticles": "The El La Los Las Le Les", "index": index})


@router.get("/getArtist")
async def get_artist(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    artist_id = request.query_params.get("id") or ""
    spotify: SpotApiClient = services["spotify"]
    if not artist_id.startswith("sa-"):
        # The player links YouTube-sourced songs by artist name; resolve that to
        # the Spotify catalog so an artist page still opens.
        results, _ = await spotify.search_artists(artist_id, limit=1)
        if not results:
            raise SubsonicError(70, "Artist not found")
        artist_id = f"sa-{results[0]['id']}"
    artist = await spotify.get_artist(artist_id[3:])
    albums, _, _ = await spotify.get_artist_albums(artist_id[3:], limit=30)
    return _ok(artist=artist_from_spotify(artist, albums=albums))


@router.get("/getArtistInfo2")
async def get_artist_info(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(artistInfo2={})


@router.get("/getAlbum")
async def get_album(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    album_id = request.query_params.get("id") or ""
    if not album_id.startswith("sl-"):
        raise SubsonicError(70, "Album not found")
    album = await services["spotify"].get_album(album_id[3:])
    return _ok(album=album_from_spotify(album, with_songs=True))


@router.get("/getAlbumList2")
async def get_album_list2(request: Request, user=Depends(current_user)) -> JSONResponse:
    params = request.query_params
    size = max(0, min(_int(params.get("size"), 10), 500))
    offset = max(0, min(_int(params.get("offset")), 2**63 - 1))
    albums = await db.album_page(
        user["user_id"], params.get("type") or "starred", size, offset, params.get("genre") or "",
    )
    return _ok(albumList2={"album": albums})


@router.get("/getTopSongs")
async def get_top_songs(request: Request, user=Depends(current_user)) -> JSONResponse:
    services = _services(request)
    artist = (request.query_params.get("artist") or "").strip()
    count = _int(request.query_params.get("count"), 10)
    if not artist:
        return _ok(topSongs={"song": []})
    tracks, _ = await services["spotify"].search_tracks(artist, limit=max(count * 2, 20))
    matched = [
        song_from_spotify(track)
        for track in tracks
        if any(
            artist.lower() in str(item.get("name") or "").lower()
            for item in track.get("artists") or []
        )
    ]
    return _ok(topSongs={"song": matched[:count]})


# --- home shelves -----------------------------------------------------------


_TODAYS_TOP_HITS = "37i9dQZF1DXcBWIGoYBM5M"
_NEW_MUSIC_FRIDAY = "37i9dQZF1DX4JAvHpjipBk"
_TOP50_PLAYLISTS = {
    "vn": "37i9dQZEVXbLdGSmz6xilI",
    "global": "37i9dQZEVXbMDoHDwVN2tF",
}
_NEW_RELEASE_PLAYLISTS = {
    "vn": "37i9dQZF1DX5G3iiHaIzdf",
    "global": _NEW_MUSIC_FRIDAY,
}
_POPULAR_PLAYLISTS = (
    "37i9dQZEVXbMDoHDwVN2tF",
    "37i9dQZEVXbLdGSmz6xilI",
    _TODAYS_TOP_HITS,
    "37i9dQZF1DX4g8Gs5nUhpp",
    "37i9dQZF1DXbYM3nMM0oPk",
    "37i9dQZF1DX0XUsuxWHRQd",
    "37i9dQZF1DWUa8ZRTfalHk",
    "37i9dQZF1DWWQRwui0ExPn",
)
_DISCOVERY_IDS = (
    *_POPULAR_PLAYLISTS,
    _NEW_MUSIC_FRIDAY,
    *_TOP50_PLAYLISTS.values(),
    *_NEW_RELEASE_PLAYLISTS.values(),
)
_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_DISCOVERY_LOCKS = {playlist_id: asyncio.Lock() for playlist_id in _DISCOVERY_IDS}


async def _discovery_playlist(spotify: SpotApiClient, playlist_id: str) -> dict[str, Any]:
    async with _DISCOVERY_LOCKS[playlist_id]:
        cached = _DISCOVERY_CACHE.get(playlist_id)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]
        playlist = await spotify.get_playlist(playlist_id)
        if playlist.get("_tracks"):
            _DISCOVERY_CACHE[playlist_id] = (time.monotonic(), playlist)
        return playlist


_TAG_RE = re.compile(r"<[^>]*>")


def _tag_space(match: re.Match[str]) -> str:
    """Keep words apart across line/paragraph breaks; other tags vanish in place."""
    tag = match.group(0).lower()
    return " " if tag.startswith("<br") or tag.startswith("</p") or tag.startswith("</div") else ""


def _plain_text(value: Any) -> str:
    """Spotify descriptions are HTML (links, <br>); cards and headers show plain text."""
    text = str(value or "")
    if "<" in text:
        text = _TAG_RE.sub(_tag_space, text)
    if "&" in text:
        text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _spotify_search_playlist_json(item: dict[str, Any]) -> dict[str, Any]:
    images = item.get("images") or []
    return {
        "id": f"spotify-playlist-{item['id']}",
        "name": item.get("name") or "Spotify Playlist",
        "owner": item.get("owner") or "Spotify",
        "public": True,
        "comment": _plain_text(item.get("description")),
        "songCount": 0,
        "duration": 0,
        "coverArt": images[0].get("url") if images else None,
    }


def _spotify_playlist_json(playlist: dict[str, Any], *, with_songs: bool = False) -> dict[str, Any]:
    tracks = [track for track in playlist.get("_tracks") or [] if track.get("id")]
    images = playlist.get("images") or ((tracks[0].get("album") or {}).get("images") if tracks else []) or []
    result = {
        "id": f"spotify-playlist-{playlist['id']}",
        "name": playlist.get("name") or "Spotify Playlist",
        "owner": "Spotify",
        "public": True,
        "comment": _plain_text(playlist.get("description")),
        "songCount": len(tracks),
        "duration": sum(round((track.get("duration_ms") or 0) / 1000) for track in tracks),
        "coverArt": images[0].get("url") if images else None,
    }
    if with_songs:
        result["entry"] = [song_from_spotify(track) for track in tracks]
    return result


async def _playlist_songs(services: dict[str, Any], playlist_id: str, count: int) -> list[dict[str, Any]]:
    try:
        playlist = await _discovery_playlist(services["spotify"], playlist_id)
    except Exception as exc:  # noqa: BLE001 - a dead playlist never breaks Home
        logger.warning("discovery playlist %s failed: %s", playlist_id, exc)
        return []
    songs = [song_from_spotify(track) for track in playlist.get("_tracks") or [] if track.get("id")]
    return songs[:count]


@router.get("/getTop50")
async def top_50(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Spotify's daily Top 50 chart for Vietnam or the world."""
    count = max(1, min(_int(request.query_params.get("count"), 20), 50))
    region = (request.query_params.get("region") or "vn").strip().lower()
    playlist_id = _TOP50_PLAYLISTS.get(region, _TOP50_PLAYLISTS["vn"])
    return _ok(top50={"song": await _playlist_songs(_services(request), playlist_id, count)})


@router.get("/getNewReleaseSongs")
async def new_release_songs(request: Request, user=Depends(current_user)) -> JSONResponse:
    """New Music Friday songs for Vietnam or the world."""
    count = max(1, min(_int(request.query_params.get("count"), 20), 100))
    scope = (request.query_params.get("scope") or "vn").strip().lower()
    playlist_id = _NEW_RELEASE_PLAYLISTS.get(scope, _NEW_RELEASE_PLAYLISTS["vn"])
    return _ok(newReleaseSongs={"song": await _playlist_songs(_services(request), playlist_id, count)})


@router.get("/getNewFromArtists")
async def new_from_artists(request: Request, user=Depends(current_user)) -> JSONResponse:
    """The newest release from each artist this user plays most, rebuilt daily."""
    count = max(1, min(_int(request.query_params.get("count"), 12), 30))
    albums = await recommend.new_from_artists(_services(request), user["user_id"], count)
    return _ok(newFromArtists={"album": albums})


@router.get("/getRandomSongs")
async def random_songs(request: Request, user=Depends(current_user)) -> JSONResponse:
    size = max(1, min(_int(request.query_params.get("size"), 50), 100))
    services = _services(request)
    spotify: SpotApiClient = services["spotify"]
    # Sample across discovery playlists so a shuffle never mirrors one chart.
    pool_ids = [pid for pid in _DISCOVERY_IDS if pid != _TODAYS_TOP_HITS]
    chosen_ids = random.sample(pool_ids, min(3, len(pool_ids)))
    playlists = await asyncio.gather(
        *(_discovery_playlist(spotify, pid) for pid in chosen_ids),
        return_exceptions=True,
    )
    songs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for playlist in playlists:
        if not isinstance(playlist, dict):
            continue
        for track in playlist.get("_tracks") or []:
            if not track.get("id"):
                continue
            song = song_from_spotify(track)
            if song["id"] not in seen:
                seen.add(song["id"])
                songs.append(song)
    if not songs:
        songs = await _playlist_songs(services, _TOP50_PLAYLISTS["global"], max(size, 20))
    random.shuffle(songs)
    return _ok(randomSongs={"song": songs[:size]})


@router.get("/getRecentlyPlayedSongs")
async def recently_played(request: Request, user=Depends(current_user)) -> JSONResponse:
    count = _int(request.query_params.get("count"), 30)
    offset = _int(request.query_params.get("offset"), 0)
    songs = await db.history_list(user["user_id"], count, offset)
    remember_library_songs(user["user_id"], songs)
    return _ok(recentlyPlayedSongs={"song": songs})


@router.get("/getSimilarSongs2")
async def similar_songs(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Songs like the seeds, from YouTube Music radio mixes.

    Two callers: Create Station sends one `id`; Smart Discover (queue suggestions)
    sends up to five `artist`/`title` pairs, repeated in order.
    """
    services = _services(request)
    count = max(1, min(_int(request.query_params.get("count"), 50), 100))
    params = request.query_params
    seeds = [{"song_id": song_id} for song_id in params.getlist("id") if song_id]
    seeds += [
        {"artist": artist, "title": title}
        for artist, title in zip(params.getlist("artist"), params.getlist("title"))
        if title
    ]
    seeds = seeds[:5]
    if not seeds:
        return _ok(similarSongs2={"song": []})
    resolved = await asyncio.gather(
        *(recommend.seed_video_id(services, **seed) for seed in seeds), return_exceptions=True
    )
    video_ids = [vid for vid in resolved if isinstance(vid, str) and vid]
    for seed, result in zip(seeds, resolved):
        if isinstance(result, Exception):
            logger.warning("similar songs: seed %s failed: %s", seed, result)
    if not video_ids:
        return _ok(similarSongs2={"song": []})
    ytmusic: YTMusicStreamService = services["ytmusic"]
    try:
        tracks = await ytmusic.get_smart_discover(video_ids, limit=count)
    except Exception as exc:  # noqa: BLE001 - no suggestions beats an error toast
        logger.warning("similar songs failed: %s", exc)
        tracks = []
    return _ok(similarSongs2={"song": [song_from_yt(recommend.watch_track(track)) for track in tracks]})


@router.get("/getGenres")
async def get_genres(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(genres={"genre": []})


@router.get("/getSongsByGenre")
async def songs_by_genre(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(songsByGenre={"song": []})


@router.get("/getTrendingPlaylists")
async def trending_playlists(request: Request, user=Depends(current_user)) -> JSONResponse:
    spotify = _services(request)["spotify"]

    async def fetch(playlist_id: str) -> dict[str, Any] | None:
        try:
            return _spotify_playlist_json(await _discovery_playlist(spotify, playlist_id))
        except Exception as exc:
            logger.warning("Popular playlist %s failed: %s", playlist_id, exc)
            return None

    # Charts and NMF have their own Home rows now; this shelf is editorial-only.
    charts = {*_TOP50_PLAYLISTS.values(), *_NEW_RELEASE_PLAYLISTS.values(), _TODAYS_TOP_HITS}
    ids = [playlist_id for playlist_id in _POPULAR_PLAYLISTS if playlist_id not in charts]
    playlists = await asyncio.gather(*(fetch(playlist_id) for playlist_id in ids))
    return _ok(playlists={"playlist": [playlist for playlist in playlists if playlist]})


_RADIO_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_MIX_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


async def _global_radios(spotify: SpotApiClient, limit: int = 12) -> list[dict[str, Any]]:
    global _RADIO_CACHE
    if _RADIO_CACHE and time.monotonic() - _RADIO_CACHE[0] < 3600:
        return _RADIO_CACHE[1][:limit]
    try:
        _, _, _, raw_playlists = await spotify.search_all("Radio", limit=20)
    except Exception as exc:  # noqa: BLE001 - a failed radio lookup never breaks Home
        logger.warning("Spotify radio mixes failed: %s", exc)
        return []
    radios = [
        _spotify_search_playlist_json(item)
        for item in raw_playlists
        if re.fullmatch(r"[A-Za-z0-9]{22}", str(item.get("id") or ""))
        and (str(item.get("owner") or "").lower() == "spotify" or "radio" in str(item.get("name") or "").lower())
    ][:limit]
    if radios:
        _RADIO_CACHE = (time.monotonic(), radios)
    return radios


@router.get("/getForYouRadios")
async def for_you_radios(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Radio mixes for the artists this user plays most, one per artist at a time."""
    uid = user["user_id"]
    cached = _MIX_CACHE.get(uid)
    if cached and time.monotonic() - cached[0] < 3600:
        return _ok(playlists={"playlist": cached[1]})
    spotify: SpotApiClient = _services(request)["spotify"]
    artists = await recommend.top_artists(uid, limit=8)
    if not artists:
        return _ok(playlists={"playlist": []})

    async def pick(artist: str) -> list[dict[str, Any]]:
        try:
            _, _, _, raw_playlists = await spotify.search_all(f"{artist} Radio", limit=6)
        except Exception as exc:  # noqa: BLE001 - one artist never sinks the row
            logger.debug("Spotify radio search failed for %s: %s", artist, exc)
            return []
        needle = artist.strip().lower()
        return [
            _spotify_search_playlist_json(item)
            for item in raw_playlists
            if re.fullmatch(r"[A-Za-z0-9]{22}", str(item.get("id") or ""))
            and needle in str(item.get("name") or "").lower()
        ]

    found = await asyncio.gather(*(pick(artist) for artist in artists), return_exceptions=True)
    lists = [items for items in found if isinstance(items, list)]
    radios: list[dict[str, Any]] = []
    seen: set[str] = set()
    # One mix per artist first, then second picks: no single artist fills the row.
    for depth in range(3):
        for items in lists:
            if depth >= len(items):
                continue
            item = items[depth]
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            radios.append(item)
            if len(radios) >= 12:
                break
        if len(radios) >= 12:
            break
    if not radios:
        radios = await _global_radios(spotify)
    if radios:
        _MIX_CACHE[uid] = (time.monotonic(), radios)
    return _ok(playlists={"playlist": radios})


# --- playlists --------------------------------------------------------------


def _playlist_json(row: dict[str, Any], entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    result = {
        "id": row["id"],
        "name": row["name"],
        "comment": row.get("comment") or "",
        "owner": row.get("owner") or "",
        "public": bool(row.get("public", 1)),
        "created": dt.datetime.fromtimestamp(row["created_at"], dt.UTC).isoformat(),
        "changed": dt.datetime.fromtimestamp(row["updated_at"], dt.UTC).isoformat(),
    }
    if entries is None:
        result.update(songCount=row["songCount"], duration=row["duration"], coverArt=row["coverArt"])
    else:
        result.update(
            songCount=len(entries), duration=sum(int(item.get("duration") or 0) for item in entries),
            coverArt=entries[0].get("coverArt") if entries else None, entry=entries,
        )
    return result


@router.get("/getPlaylists")
async def get_playlists(request: Request, user=Depends(current_user)) -> JSONResponse:
    if _truthy(request.query_params.get("summary")):
        rows = await db.playlist_summaries(user["user_id"])
        return _ok(playlists={"playlist": [_playlist_json(row) for row in rows]})
    rows = await db.playlists_for(user["user_id"])
    # Each card has a Play button for its first song. Detail loads the selected list.
    for row in rows:
        remember_library_songs(user["user_id"], row["entry"][:1])
    playlists = [_playlist_json(row, row["entry"]) for row in rows]
    return _ok(playlists={"playlist": playlists})


@router.get("/getPlaylist")
async def get_playlist(request: Request, user=Depends(current_user)) -> JSONResponse:
    playlist_id = request.query_params.get("id") or ""
    if playlist_id.startswith("spotify-playlist-"):
        spotify_id = playlist_id.removeprefix("spotify-playlist-")
        if not re.fullmatch(r"[A-Za-z0-9]{22}", spotify_id):
            raise SubsonicError(70, "Playlist not found")
        spotify = _services(request)["spotify"]
        try:
            if spotify_id in _DISCOVERY_IDS:
                playlist = await _discovery_playlist(spotify, spotify_id)
            else:
                playlist = await spotify.get_playlist(spotify_id)
        except Exception as exc:
            logger.warning("Spotify playlist %s failed: %s", spotify_id, exc)
            raise SubsonicError(70, "Spotify playlist is unavailable. Try again later.") from exc
        return _ok(playlist=_spotify_playlist_json(playlist, with_songs=True))
    full = await db.playlist(playlist_id, user["user_id"])
    if not full:
        raise SubsonicError(70, "Playlist not found")
    remember_library_songs(user["user_id"], full["entry"])
    return _ok(playlist=_playlist_json(full, full.get("entry") or []))


@router.get("/createPlaylist")
async def create_playlist(request: Request, user=Depends(current_user)) -> JSONResponse:
    name = (request.query_params.get("name") or "").strip()
    song_ids = request.query_params.getlist("songId")
    if not name:
        raise SubsonicError(10, "Playlist name required")
    playlist_id = await db.create_playlist(user, name, song_ids)
    full = await db.playlist(playlist_id, user["user_id"])
    return _ok(playlist=_playlist_json(full or {}, full.get("entry") or []))


@router.get("/updatePlaylist")
async def update_playlist(request: Request, user=Depends(current_user)) -> JSONResponse:
    playlist_id = request.query_params.get("playlistId") or ""
    name = request.query_params.get("name")
    comment = request.query_params.get("comment")
    public_param = request.query_params.get("public")
    add_ids = request.query_params.getlist("songIdToAdd")
    remove_indexes = [
        _int(value)
        for value in request.query_params.getlist("songIndexToRemove")
        if str(value).strip().lstrip("-").isdigit()
    ]
    await db.update_playlist(
        playlist_id,
        user["user_id"],
        name=name,
        comment=comment,
        public=_truthy(public_param) if public_param is not None else None,
        add_ids=[item for item in add_ids if item],
        remove_indexes=remove_indexes,
    )
    return _ok()


@router.get("/deletePlaylist")
async def delete_playlist(request: Request, user=Depends(current_user)) -> JSONResponse:
    await db.delete_playlist(request.query_params.get("id") or "", user["user_id"])
    return _ok()


# --- queue / scrobble -------------------------------------------------------


@router.get("/getPlayQueue")
async def get_play_queue(request: Request, user=Depends(current_user)) -> JSONResponse:
    queue = await db.get_queue(user["user_id"])
    if not queue:
        return _ok()
    remember_library_songs(user["user_id"], queue["entry"])
    return _ok(
        playQueue={
            "entry": queue["entry"],
            "current": queue["current"],
            "position": queue["position"],
        }
    )


@router.get("/savePlayQueue")
async def save_play_queue(request: Request, user=Depends(current_user)) -> JSONResponse:
    song_ids = request.query_params.getlist("id")
    current = request.query_params.get("current")
    position = _float(request.query_params.get("position"), 0.0)
    await db.save_queue(user["user_id"], song_ids, current, position)
    return _ok()


@router.get("/scrobble")
async def scrobble(request: Request, user=Depends(current_user)) -> JSONResponse:
    # Only completed plays matter: there is no external "now playing" service.
    if not _truthy(request.query_params.get("submission")):
        return _ok()
    song_id = request.query_params.get("id") or ""
    song = await _services(request)["stream"].song_meta(song_id, user["user_id"])
    if song:
        # Offline clients (e.g. Arpeggi) cache plays and submit the original
        # `time` (Unix seconds) once back online; honour it when provided.
        await db.history_add(user["user_id"], song, played_at=_int(request.query_params.get("time"), 0))
    return _ok()


@router.get("/getRecommendations")
async def get_recommendations(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Home's "For You" shelves, seeded by the user's own play history and likes."""
    refresh = _truthy(request.query_params.get("refresh"))
    shelves = await recommend.shelves(_services(request), user["user_id"], refresh=refresh)
    return _ok(recommendations={"shelf": shelves})


@router.get("/getDiscoverWeekly")
async def discover_weekly(request: Request, user=Depends(current_user)) -> JSONResponse:
    """This week's mixtape; a fresh set of seeds each ISO week (empty without history)."""
    songs = await recommend.discover_songs(_services(request), user["user_id"])
    return _ok(discoverWeekly={"song": songs})


@router.get("/getDailyMixes")
async def daily_mixes(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Today's Daily Mix cards with artist collage art (songs load on first play)."""
    cards = await recommend.daily_mixes(_services(request), user["user_id"])
    return _ok(dailyMixes=cards)


@router.get("/getDailyMix")
async def daily_mix(request: Request, user=Depends(current_user)) -> JSONResponse:
    """Songs of one Daily Mix; built and cached per user per day."""
    index = _int(request.query_params.get("index"), 1)
    songs = await recommend.daily_mix_songs(_services(request), user["user_id"], index)
    return _ok(dailyMix={"song": songs})


# --- library admin (removed in the slim app) --------------------------------


@router.get("/getScanStatus")
async def scan_status(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(scanStatus={"scanning": False, "count": 0})


@router.get("/startScan")
async def start_scan(request: Request, user=Depends(current_user)) -> JSONResponse:
    return _ok(scanStatus={"scanning": False, "count": 0})
