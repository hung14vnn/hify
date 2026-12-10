"""Home recommendation shelves built from the user's own play history and likes.

No external taste service: plays (recency-weighted) and likes pick the seed
tracks, and YouTube Music radio expands them into songs, artists and albums.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

import db
from models import album_from_spotify, artist_from_spotify, song_from_yt
from providers import start_lookup
from providers.spotapi_client import SpotApiClient
from providers.ytmusic_stream_service import YTMusicStreamService

logger = logging.getLogger(__name__)

HISTORY_DAYS = 180
HALF_LIFE_DAYS = 30.0
RECENT_DAYS = 60
MAX_SEEDS = 5
MAX_PER_ARTIST = 2
SONG_SHELF_SIZE = 25
ARTIST_SHELF_SIZE = 12
ALBUM_SHELF_SIZE = 10
CACHE_TTL_S = 30 * 60

_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_WEEK_CACHE: dict[str, tuple[str, list[dict[str, Any]]]] = {}
_DAILY_CACHE: dict[tuple[str, int], tuple[str, list[dict[str, Any]]]] = {}
_CARDS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_IMG_CACHE: dict[str, tuple[float, str | None]] = {}
_CARDS_TTL_S = 6 * 3600
_IMG_TTL_S = 24 * 3600


def watch_track(track: dict[str, Any]) -> dict[str, Any]:
    """A radio (watch playlist) track in the shape `song_from_yt` reads: it carries
    `length` ("3:46") and `thumbnail` instead of a duration and `thumbnails`."""
    out = dict(track)
    if "thumbnails" not in out and out.get("thumbnail"):
        out["thumbnails"] = out["thumbnail"]
    length = str(out.get("length") or "")
    if not out.get("duration_seconds") and re.fullmatch(r"\d+(:\d{1,2}){1,2}", length):
        seconds = 0
        for part in length.split(":"):
            seconds = seconds * 60 + int(part)
        out["duration_seconds"] = seconds
    return out


async def seed_video_id(
    services: dict[str, Any], song_id: str = "", artist: str = "", title: str = ""
) -> str | None:
    """The YouTube Music video a seed track maps to (radio mixes are keyed by video)."""
    if song_id.startswith("yt-"):
        return song_id[3:] or None
    if song_id.startswith("ytv-"):
        return song_id[4:] or None
    if song_id:
        meta = await services["stream"].song_meta(song_id)
        if meta:
            artist = str(meta.get("artist") or "")
            title = str(meta.get("title") or "")
    if not title and not artist:
        return None
    ytmusic: YTMusicStreamService = services["ytmusic"]
    query = f"{artist} {title}".strip()
    results = await ytmusic.search_tracks(query, limit=1)
    return str(results[0]["videoId"]) if results else None


def _artist_of(payload: dict[str, Any]) -> str:
    return str(payload.get("displayArtist") or payload.get("artist") or "").strip()


def _track_key(payload: dict[str, Any]) -> tuple[str, str]:
    return (_artist_of(payload).lower(), str(payload.get("title") or "").strip().lower())


def _artist_keys(name: str) -> set[str]:
    """Lowercased names a credit string covers ("A, B" also knows "A" and "B")."""
    return {part.strip().lower() for part in name.split(",") if part.strip()}


@dataclass
class Affinity:
    """Ranked taste signals from history plus liked songs, artists and albums."""

    tracks: list[dict[str, Any]] = field(default_factory=list)
    pool: list[dict[str, Any]] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    recent: set[tuple[str, str]] = field(default_factory=set)
    known_artists: set[str] = field(default_factory=set)


_pending_affinity: dict[str, asyncio.Task[Affinity]] = {}


async def _affinity(user_id: str) -> Affinity:
    # Concurrent Home shelves share a read. A later request sees new plays and likes.
    task = _pending_affinity.get(user_id)
    if task is None:
        task = start_lookup(_pending_affinity, user_id, _build_affinity(user_id))
    return await asyncio.shield(task)


async def _build_affinity(user_id: str) -> Affinity:
    now = int(time.time())
    plays = await db.history_plays(user_id, now - HISTORY_DAYS * 86400)
    liked_songs = await db.list_stars("song", user_id)
    liked_artists = await db.list_stars("artist", user_id)
    liked_albums = await db.list_stars("album", user_id)

    scores: dict[tuple[str, str], float] = {}
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    artist_scores: dict[str, float] = {}
    recent: set[tuple[str, str]] = set()
    known_artists: set[str] = set()

    for payload, played_at in plays:
        key = _track_key(payload)
        artist = _artist_of(payload)
        if not key[1] or not artist:
            continue
        age_days = max(0.0, (now - played_at) / 86400)
        weight = 0.5 ** (age_days / HALF_LIFE_DAYS)
        scores[key] = scores.get(key, 0.0) + weight
        latest.setdefault(key, payload)
        artist_scores[artist] = artist_scores.get(artist, 0.0) + weight
        known_artists |= _artist_keys(artist)
        if now - played_at <= RECENT_DAYS * 86400:
            recent.add(key)

    for payload in liked_songs:
        key = _track_key(payload)
        artist = _artist_of(payload)
        if not key[1] or not artist:
            continue
        # A like is worth a handful of recent plays, but it also means "known".
        scores[key] = scores.get(key, 0.0) + 3.0
        latest.setdefault(key, payload)
        artist_scores[artist] = artist_scores.get(artist, 0.0) + 3.0
        known_artists |= _artist_keys(artist)
        recent.add(key)

    for payload in liked_artists:
        name = str(payload.get("name") or "").strip()
        if not name:
            continue
        artist_scores[name] = artist_scores.get(name, 0.0) + 4.0
        known_artists |= _artist_keys(name)

    for payload in liked_albums:
        artist = _artist_of(payload)
        if artist:
            artist_scores[artist] = artist_scores.get(artist, 0.0) + 2.0
            known_artists |= _artist_keys(artist)

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    artists = [name for name, _ in sorted(artist_scores.items(), key=lambda item: item[1], reverse=True)]

    seeds: list[dict[str, Any]] = []
    per_artist: dict[str, int] = {}
    for key, _ in ranked:
        payload = latest[key]
        artist = _artist_of(payload).lower()
        if per_artist.get(artist, 0) >= MAX_PER_ARTIST:
            continue
        per_artist[artist] = per_artist.get(artist, 0) + 1
        seeds.append(payload)
        if len(seeds) >= MAX_SEEDS:
            break

    # A liked artist with no played song still gets a station (seeded by its name).
    for name in artists:
        if len(seeds) >= MAX_SEEDS:
            break
        if name.lower() in per_artist:
            continue
        per_artist[name.lower()] = 1
        seeds.append({"artist": name, "title": ""})

    pool = [latest[key] for key, _ in ranked[:80]]
    return Affinity(
        tracks=seeds,
        pool=pool,
        artists=artists,
        recent=recent,
        known_artists=known_artists,
    )


async def top_artists(user_id: str, limit: int = 8) -> list[str]:
    """The user's strongest artists lately, best first (history plus likes)."""
    affinity = await _affinity(user_id)
    return affinity.artists[:limit]


async def _radio_for_seeds(
    services: dict[str, Any], seeds: list[dict[str, Any]], recent: set[tuple[str, str]]
) -> list[tuple[str, list[dict[str, Any]]]]:
    """(seed artist, radio songs) per seed, in taste order."""
    ytmusic: YTMusicStreamService = services["ytmusic"]
    resolved = await asyncio.gather(
        *(
            seed_video_id(
                services,
                str(seed.get("id") or ""),
                _artist_of(seed),
                str(seed.get("title") or ""),
            )
            for seed in seeds
        ),
        return_exceptions=True,
    )
    seed_artists = [_artist_of(seed) for seed in seeds]
    pairs = [
        (artist, vid)
        for artist, vid in zip(seed_artists, resolved)
        if isinstance(vid, str) and vid
    ]
    if not pairs:
        return []

    radios = await asyncio.gather(
        *(ytmusic.get_smart_discover([vid], limit=SONG_SHELF_SIZE) for _, vid in pairs),
        return_exceptions=True,
    )
    out: list[tuple[str, list[dict[str, Any]]]] = []
    for (artist, _), radio in zip(pairs, radios):
        if isinstance(radio, Exception):
            logger.warning("recommend radio for %s failed: %s", artist, radio)
            continue
        songs = [song_from_yt(watch_track(track)) for track in radio]
        songs = [s for s in songs if _track_key(s) not in recent]
        out.append((artist, songs))
    return out


def _merge_songs(by_seed: list[tuple[str, list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i in range(SONG_SHELF_SIZE):
        for _, songs in by_seed:
            if i >= len(songs):
                continue
            song = songs[i]
            song_id = str(song.get("id") or "")
            if not song_id or song_id in seen:
                continue
            seen.add(song_id)
            merged.append(song)
            if len(merged) >= SONG_SHELF_SIZE:
                return merged
    return merged


def _artist_candidates(by_seed: list[tuple[str, list[dict[str, Any]]]], known: set[str]) -> list[tuple[str, str]]:
    """(artist name, seed it came from) round-robin across seeds, unknown only."""
    per_seed: list[list[str]] = []
    seen: set[str] = set()
    for seed_artist, songs in by_seed:
        names: list[str] = []
        for song in songs:
            for name in str(song.get("artist") or "").split(", "):
                key = name.strip().lower()
                if not key or key in known or key in seen:
                    continue
                seen.add(key)
                names.append(name.strip())
        per_seed.append(names)
        known.add(seed_artist.strip().lower())

    picks: list[tuple[str, str]] = []
    for i in range(ARTIST_SHELF_SIZE):
        for (seed_artist, _), names in zip(by_seed, per_seed):
            if i < len(names):
                picks.append((names[i], seed_artist))
                if len(picks) >= ARTIST_SHELF_SIZE:
                    return picks
    return picks


async def _artist_shelf(
    services: dict[str, Any], affinity: Affinity, by_seed: list[tuple[str, list[dict[str, Any]]]]
) -> list[dict[str, Any]]:
    picks = _artist_candidates(by_seed, set(affinity.known_artists))
    if not picks:
        return []
    spotify: SpotApiClient = services["spotify"]

    async def card(name: str, seed: str) -> dict[str, Any]:
        item: dict[str, Any] = {"id": name, "name": name}  # getArtist also resolves a plain name
        try:
            results, _ = await spotify.search_artists(name, limit=1)
            if results:
                item = artist_from_spotify(results[0])
        except Exception as exc:  # noqa: BLE001 - a card without a picture is still a pick
            logger.debug("spotify artist lookup failed for %s: %s", name, exc)
        item["reason"] = f"Because you listened to {seed}"
        return item

    return list(await asyncio.gather(*(card(name, seed) for name, seed in picks)))


async def _album_shelf(services: dict[str, Any], artists: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One album from each recommended artist (a full album over singles/EPs)."""
    spotify: SpotApiClient = services["spotify"]

    async def pick(artist: dict[str, Any]) -> dict[str, Any] | None:
        artist_id = str(artist.get("id") or "")
        if not artist_id.startswith("sa-"):
            return None  # no catalog match: nothing to open
        albums, _, _ = await spotify.get_artist_albums(artist_id[3:], limit=10)
        chosen = next((a for a in albums if a.get("album_type") == "album"), albums[0] if albums else None)
        if not chosen:
            return None
        if not chosen.get("artists") and artist.get("name"):
            chosen = {**chosen, "artists": [{"id": artist_id[3:], "name": artist["name"]}]}
        item = album_from_spotify(chosen)
        if artist.get("reason"):
            item["reason"] = artist["reason"]
        return item

    results = await asyncio.gather(
        *(pick(artist) for artist in artists[:ALBUM_SHELF_SIZE]), return_exceptions=True
    )
    return [album for album in results if isinstance(album, dict)]


async def _build(services: dict[str, Any], user_id: str) -> list[dict[str, Any]]:
    affinity = await _affinity(user_id)
    if not affinity.tracks:
        return []
    by_seed = await _radio_for_seeds(services, affinity.tracks, affinity.recent)
    songs = _merge_songs(by_seed)
    if not songs:
        return []

    shelves: list[dict[str, Any]] = [{
        "key": "for-you-songs",
        "kind": "song",
        "title": "Made for You",
        "subtitle": "Based on your listening history",
        "song": songs,
    }]
    artists = await _artist_shelf(services, affinity, by_seed)
    if artists:
        shelves.append({
            "key": "for-you-artists",
            "kind": "artist",
            "title": "Artists You Might Like",
            "artist": artists,
        })
        try:
            albums = await _album_shelf(services, artists)
        except Exception as exc:  # noqa: BLE001 - the other shelves still show
            logger.warning("recommend albums failed: %s", exc)
            albums = []
        if albums:
            shelves.append({
                "key": "for-you-albums",
                "kind": "album",
                "title": "Albums You Might Like",
                "album": albums,
            })
    return shelves


def _week_key(now: float | None = None) -> str:
    return time.strftime("%G-W%V", time.gmtime(now))


def _daily_groups(affinity: Affinity, max_mixes: int = 6) -> list[list[str]]:
    """Top artists spread round-robin over up to six two-artist Daily Mixes."""
    names = list(dict.fromkeys(name.strip() for name in affinity.artists if name.strip()))[:12]
    if not names:
        return []
    count = min(max_mixes, max(1, (len(names) + 1) // 2))
    groups: list[list[str]] = [[] for _ in range(count)]
    for i, name in enumerate(names):
        groups[i % count].append(name)
    return groups


async def _artist_image(services: dict[str, Any], name: str) -> str | None:
    spotify: SpotApiClient | None = services.get("spotify")
    if not spotify:
        return None
    key = name.strip().lower()
    cached = _IMG_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < _IMG_TTL_S:
        return cached[1]
    image: str | None = None
    try:
        results, _ = await spotify.search_artists(name, limit=1)
        images = (results[0].get("images") or []) if results else []
        if images and isinstance(images[0], dict) and images[0].get("url"):
            image = str(images[0]["url"])
    except Exception as exc:  # noqa: BLE001 - a cover-less card is still usable
        logger.debug("spotify artist image failed for %s: %s", name, exc)
    _IMG_CACHE[key] = (time.monotonic(), image)
    return image


async def daily_mixes(services: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Today's Daily Mix cards plus collage art (songs are built on first play)."""
    cached = _CARDS_CACHE.get(user_id)
    if cached and time.monotonic() - cached[0] < _CARDS_TTL_S:
        return cached[1]
    affinity = await _affinity(user_id)
    groups = _daily_groups(affinity)
    if not groups:
        return {"mix": [], "discover": {"images": []}}

    names = list(dict.fromkeys(
        [name for group in groups for name in group] + affinity.artists[:4]
    ))
    images = await asyncio.gather(*(_artist_image(services, name) for name in names))
    by_name = {name.lower(): image for name, image in zip(names, images)}
    mixes = [
        {
            "id": f"daily-{i + 1}",
            "index": i + 1,
            "name": f"Daily Mix {i + 1}",
            "subtitle": " · ".join(group),
            "images": [by_name[name.lower()] for name in group if by_name.get(name.lower())],
        }
        for i, group in enumerate(groups)
    ]
    discover = [
        image for name in affinity.artists[:4] if (image := by_name.get(name.lower()))
    ]
    result = {"mix": mixes, "discover": {"images": discover}}
    _CARDS_CACHE[user_id] = (time.monotonic(), result)
    return result


async def daily_mix_songs(
    services: dict[str, Any], user_id: str, index: int, limit: int = 20
) -> list[dict[str, Any]]:
    """Songs for one Daily Mix, rebuilt once per day and cached until tomorrow."""
    affinity = await _affinity(user_id)
    groups = _daily_groups(affinity)
    if not 1 <= index <= len(groups):
        return []
    day = time.strftime("%Y-%m-%d")
    cached = _DAILY_CACHE.get((user_id, index))
    if cached and cached[0] == day:
        return cached[1]

    seeds: list[dict[str, Any]] = []
    for name in groups[index - 1][:3]:
        key = name.lower()
        match = next(
            (p for p in affinity.pool if key in _artist_keys(_artist_of(p))),
            None,
        )
        seeds.append(match or {"artist": name, "title": ""})
    by_seed = await _radio_for_seeds(services, seeds, affinity.recent)
    songs = _merge_songs(by_seed)[:limit]
    if songs:
        _DAILY_CACHE[(user_id, index)] = (day, songs)
    return songs


async def discover_songs(
    services: dict[str, Any], user_id: str, limit: int = SONG_SHELF_SIZE
) -> list[dict[str, Any]]:
    """A weekly mixtape: seeds reshuffle once per ISO week, radio fills the rest."""
    week = _week_key()
    cached = _WEEK_CACHE.get(user_id)
    if cached and cached[0] == week:
        return cached[1]
    affinity = await _affinity(user_id)
    if not affinity.pool:
        return []

    candidates = list(affinity.pool)
    random.Random(f"{user_id}:{week}").shuffle(candidates)
    seeds: list[dict[str, Any]] = []
    per_artist: dict[str, int] = {}
    for payload in candidates:
        artist = _artist_of(payload).lower()
        if per_artist.get(artist, 0) >= MAX_PER_ARTIST:
            continue
        per_artist[artist] = per_artist.get(artist, 0) + 1
        seeds.append(payload)
        if len(seeds) >= MAX_SEEDS:
            break
    if not seeds:
        return []

    by_seed = await _radio_for_seeds(services, seeds, affinity.recent)
    songs = _merge_songs(by_seed)[:limit]
    if songs:
        _WEEK_CACHE[user_id] = (week, songs)
    return songs


_NEW_FROM_ARTISTS_CACHE: dict[str, tuple[str, list[dict[str, Any]]]] = {}


async def new_from_artists(
    services: dict[str, Any], user_id: str, limit: int = 12
) -> list[dict[str, Any]]:
    """The newest release from each artist this user plays most, rebuilt daily."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    cached = _NEW_FROM_ARTISTS_CACHE.get(user_id)
    if cached and cached[0] == day:
        return cached[1][:limit]

    names = await top_artists(user_id, limit=6)
    if not names:
        return []
    spotify: SpotApiClient = services["spotify"]

    async def newest(name: str) -> tuple[str, dict[str, Any]] | None:
        try:
            found, _ = await spotify.search_artists(name, limit=1)
            if not found:
                return None
            artist = found[0]
            albums, _, _ = await spotify.get_artist_albums(str(artist.get("id") or ""), limit=8)
        except Exception as exc:  # noqa: BLE001 - one artist never sinks the row
            logger.debug("new release lookup failed for %s: %s", name, exc)
            return None
        dated = [album for album in albums if album.get("release_date") and album.get("id")]
        if not dated:
            return None
        album = max(dated, key=lambda item: str(item.get("release_date")))
        return str(album.get("release_date")), album_from_spotify(album)

    found = await asyncio.gather(*(newest(name) for name in names), return_exceptions=True)
    pairs = sorted(
        (pair for pair in found if isinstance(pair, tuple)),
        key=lambda pair: pair[0],
        reverse=True,
    )
    albums: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, album in pairs:
        album_id = str(album.get("id") or "")
        if not album_id or album_id in seen:
            continue
        seen.add(album_id)
        albums.append(album)
    if albums:
        _NEW_FROM_ARTISTS_CACHE[user_id] = (day, albums)
    return albums[:limit]


async def shelves(services: dict[str, Any], user_id: str, refresh: bool = False) -> list[dict[str, Any]]:
    """Cached recommendation shelves for Home; empty when there is no history yet."""
    cached = _CACHE.get(user_id)
    if cached and not refresh and time.monotonic() - cached[0] < CACHE_TTL_S:
        return cached[1]
    shelves_out = await _build(services, user_id)
    if shelves_out:
        _CACHE[user_id] = (time.monotonic(), shelves_out)
    return shelves_out
