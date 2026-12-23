from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    username   TEXT NOT NULL,
    email      TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'user',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

-- Stable per-user key for Subsonic clients that authenticate with u/p or u/t/s
-- (MD5(password + salt)). Subsonic token auth requires a reversible secret on
-- the server, so this key is separate from bearer session tokens (which are hashed).
CREATE TABLE IF NOT EXISTS subsonic_keys (
    user_id      TEXT PRIMARY KEY,
    api_key      TEXT NOT NULL UNIQUE,
    created_at   INTEGER NOT NULL,
    enc_password TEXT
);

CREATE TABLE IF NOT EXISTS liked_tracks (
    user_id    TEXT NOT NULL,
    track_id   TEXT NOT NULL,
    payload    TEXT NOT NULL,
    starred_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, track_id)
);

CREATE TABLE IF NOT EXISTS saved_artists (
    user_id    TEXT NOT NULL,
    artist_id  TEXT NOT NULL,
    payload    TEXT NOT NULL,
    starred_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, artist_id)
);

CREATE TABLE IF NOT EXISTS saved_albums (
    user_id    TEXT NOT NULL,
    album_id   TEXT NOT NULL,
    payload    TEXT NOT NULL,
    starred_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, album_id)
);
CREATE INDEX IF NOT EXISTS idx_saved_albums_starred
    ON saved_albums(user_id, starred_at DESC, album_id);

CREATE TABLE IF NOT EXISTS playlists (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    name       TEXT NOT NULL,
    comment    TEXT NOT NULL DEFAULT '',
    owner      TEXT NOT NULL DEFAULT '',
    public     INTEGER NOT NULL DEFAULT 1,
    cover      TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_playlists_user ON playlists(user_id);

CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id TEXT NOT NULL,
    position    INTEGER NOT NULL,
    track_id    TEXT NOT NULL,
    payload     TEXT NOT NULL,
    PRIMARY KEY (playlist_id, position)
);

CREATE TABLE IF NOT EXISTS play_history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   TEXT NOT NULL,
    track_id  TEXT NOT NULL,
    payload   TEXT NOT NULL,
    played_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_user ON play_history(user_id, played_at DESC);

CREATE TABLE IF NOT EXISTS auto_mix_recordings (
    recording_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    intro_seconds REAL NOT NULL,
    outro_seconds REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS play_queue (
    user_id    TEXT PRIMARY KEY,
    payload    TEXT NOT NULL,
    current    TEXT,
    position   REAL NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_prefs (
    user_id TEXT PRIMARY KEY,
    quality TEXT NOT NULL DEFAULT 'LOSSLESS'
);

CREATE TABLE IF NOT EXISTS legacy_users (
    user_id       TEXT PRIMARY KEY,
    username      TEXT NOT NULL COLLATE NOCASE UNIQUE,
    display_name  TEXT NOT NULL DEFAULT '',
    email         TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',
    created_at    INTEGER NOT NULL,
    last_login_at INTEGER
);

CREATE TABLE IF NOT EXISTS legacy_downloads (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    track_id     TEXT,
    title        TEXT NOT NULL,
    artist       TEXT NOT NULL,
    album        TEXT NOT NULL,
    file_path    TEXT,
    file_format  TEXT,
    bit_rate     INTEGER,
    sample_rate  INTEGER,
    bit_depth    INTEGER,
    source       TEXT,
    status       TEXT,
    created_at   INTEGER NOT NULL,
    payload      TEXT
);
CREATE INDEX IF NOT EXISTS idx_legacy_downloads_user
    ON legacy_downloads(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS stream_resolve_cache (
    cache_key  TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    target_id  TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS flac_file_cache (
    track_key   TEXT PRIMARY KEY,
    rel_path    TEXT NOT NULL,
    size        INTEGER NOT NULL DEFAULT 0,
    sample_rate INTEGER,
    bit_depth   INTEGER,
    created_at  INTEGER NOT NULL,
    last_used   INTEGER NOT NULL
);
"""


def _connect(path: Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path or settings.music_db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    settings.music_db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        conn.executescript(SCHEMA)
        # Last.fm linking was removed; drop the leftover table holding session keys.
        conn.execute("DROP TABLE IF EXISTS lastfm_connections")
        # Older databases predate the sample_rate / bit_depth columns.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(flac_file_cache)")}
        if "sample_rate" not in cols:
            conn.execute("ALTER TABLE flac_file_cache ADD COLUMN sample_rate INTEGER")
        if "bit_depth" not in cols:
            conn.execute("ALTER TABLE flac_file_cache ADD COLUMN bit_depth INTEGER")
        sub_cols = {row[1] for row in conn.execute("PRAGMA table_info(subsonic_keys)")}
        if "enc_password" not in sub_cols:
            conn.execute("ALTER TABLE subsonic_keys ADD COLUMN enc_password TEXT")
        # One-time migration: the old default was HI_RES_LOSSLESS. Anyone still on
        # that value never actively chose it, so move them to the new LOSSLESS
        # default; explicit choices (HIGH/LOW/LOSSLESS) are left alone.
        if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            conn.execute(
                "UPDATE user_prefs SET quality = 'LOSSLESS' WHERE quality = 'HI_RES_LOSSLESS'"
            )
            conn.execute("PRAGMA user_version = 1")
        conn.commit()


async def _run(fn):  # type: ignore[no-untyped-def]
    return await asyncio.to_thread(fn)


def auto_mix_info(recording_id: str, version: int) -> dict[str, float] | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT intro_seconds, outro_seconds FROM auto_mix_recordings WHERE recording_id = ? AND version = ?",
            (recording_id, version),
        ).fetchone()
        return {"introSeconds": row[0], "outroSeconds": row[1]} if row else None


def save_auto_mix_info(recording_id: str, version: int, intro: float, outro: float) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO auto_mix_recordings VALUES (?, ?, ?, ?) ON CONFLICT(recording_id) DO UPDATE SET "
            "version = excluded.version, intro_seconds = excluded.intro_seconds, outro_seconds = excluded.outro_seconds "
            "WHERE excluded.version >= auto_mix_recordings.version",
            (recording_id, version, intro, outro),
        )


@contextmanager
def _open_conn():
    cm = _connect()
    if isinstance(cm, sqlite3.Connection):
        with closing(cm) as conn, conn:
            yield conn
    else:
        with cm as conn:
            yield conn


def _get_stream_resolve(cache_key: str, max_age_s: int) -> tuple[str, str] | None:
    cutoff = int(time.time()) - max_age_s
    try:
        with _open_conn() as conn:
            row = conn.execute(
                "SELECT provider, target_id FROM stream_resolve_cache WHERE cache_key = ? AND updated_at >= ?",
                (cache_key, cutoff),
            ).fetchone()
            return (str(row[0]), str(row[1])) if row else None
    except sqlite3.OperationalError:
        return None


def _save_stream_resolve(cache_key: str, provider: str, target_id: str) -> None:
    now = int(time.time())
    try:
        with _open_conn() as conn:
            conn.execute(
                "INSERT INTO stream_resolve_cache (cache_key, provider, target_id, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET provider = excluded.provider, "
                "target_id = excluded.target_id, updated_at = excluded.updated_at",
                (cache_key, provider, target_id, now),
            )
    except sqlite3.OperationalError:
        pass


async def get_stream_resolve(cache_key: str, max_age_s: int = 7 * 86400) -> tuple[str, str] | None:
    return await _run(lambda: _get_stream_resolve(cache_key, max_age_s))


async def save_stream_resolve(cache_key: str, provider: str, target_id: str) -> None:
    await _run(lambda: _save_stream_resolve(cache_key, provider, target_id))


# --- local FLAC file cache --------------------------------------------------


def _get_flac_file(track_key: str) -> tuple[str, int, int | None, int | None] | None:
    with _open_conn() as conn:
        row = conn.execute(
            "SELECT rel_path, size, sample_rate, bit_depth FROM flac_file_cache WHERE track_key = ?",
            (track_key,),
        ).fetchone()
        if not row:
            return None
        return (str(row[0]), int(row[1]), row[2], row[3])


def _touch_flac_file(track_key: str) -> None:
    with _open_conn() as conn:
        conn.execute(
            "UPDATE flac_file_cache SET last_used = ? WHERE track_key = ?",
            (int(time.time()), track_key),
        )


def _save_flac_file(
    track_key: str, rel_path: str, size: int, sample_rate: int | None, bit_depth: int | None
) -> None:
    now = int(time.time())
    with _open_conn() as conn:
        conn.execute(
            "INSERT INTO flac_file_cache "
            "(track_key, rel_path, size, sample_rate, bit_depth, created_at, last_used) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(track_key) DO UPDATE SET "
            "rel_path = excluded.rel_path, size = excluded.size, sample_rate = excluded.sample_rate, "
            "bit_depth = excluded.bit_depth, last_used = excluded.last_used",
            (track_key, rel_path, size, sample_rate, bit_depth, now, now),
        )


def _delete_flac_file(track_key: str) -> None:
    with _open_conn() as conn:
        conn.execute("DELETE FROM flac_file_cache WHERE track_key = ?", (track_key,))


def _flac_cache_rows() -> list[tuple[str, str, int, int]]:
    with _open_conn() as conn:
        return [
            (str(r[0]), str(r[1]), int(r[2]), int(r[3]))
            for r in conn.execute(
                "SELECT track_key, rel_path, size, last_used FROM flac_file_cache"
            )
        ]


async def get_flac_file(track_key: str) -> tuple[str, int, int | None, int | None] | None:
    return await _run(lambda: _get_flac_file(track_key))


async def touch_flac_file(track_key: str) -> None:
    await _run(lambda: _touch_flac_file(track_key))


async def save_flac_file(
    track_key: str, rel_path: str, size: int, sample_rate: int | None, bit_depth: int | None
) -> None:
    await _run(lambda: _save_flac_file(track_key, rel_path, size, sample_rate, bit_depth))


async def delete_flac_file(track_key: str) -> None:
    await _run(lambda: _delete_flac_file(track_key))


async def flac_cache_rows() -> list[tuple[str, str, int, int]]:
    return await _run(_flac_cache_rows)


def _flac_meta_rows() -> list[tuple[str, int, int | None, int | None]]:
    with _open_conn() as conn:
        return [
            (str(r[0]), int(r[1] or 0), r[2], r[3])
            for r in conn.execute(
                "SELECT track_key, size, sample_rate, bit_depth FROM flac_file_cache"
            )
        ]


async def flac_meta_rows() -> list[tuple[str, int, int | None, int | None]]:
    return await _run(_flac_meta_rows)


# --- sessions ---------------------------------------------------------------


def _create_session(
    token_hash: str, user: dict[str, Any], ttl_days: int
) -> None:
    now = int(time.time())
    expires = now + ttl_days * 86400
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sessions"
            " (token_hash, user_id, username, email, role, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_hash, user["id"], user["name"], user["email"], user["role"], now, expires),
        )
        conn.commit()


async def create_session(token_hash: str, user: dict[str, Any]) -> None:
    await _run(lambda: _create_session(token_hash, user, settings.session_ttl_days))


def _get_session(token_hash: str) -> dict[str, Any] | None:
    now = int(time.time())
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE token_hash = ? AND expires_at > ?",
            (token_hash, now),
        ).fetchone()
        return dict(row) if row else None


async def get_session(token_hash: str) -> dict[str, Any] | None:
    return await _run(lambda: _get_session(token_hash))


def _delete_session(token_hash: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        conn.commit()


async def delete_session(token_hash: str) -> None:
    await _run(lambda: _delete_session(token_hash))


# --- OpenSubsonic client keys ------------------------------------------------


def _subsonic_key(user_id: str, *, rotate: bool = False, create: bool = True) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT api_key FROM subsonic_keys WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is not None and not rotate:
            return str(row["api_key"])
        if not create:
            return None
        key = secrets.token_urlsafe(24)
        conn.execute(
            "INSERT INTO subsonic_keys (user_id, api_key, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET api_key = excluded.api_key,"
            " created_at = excluded.created_at",
            (user_id, key, int(time.time())),
        )
        conn.commit()
        return key


async def subsonic_key(
    user_id: str, *, rotate: bool = False, create: bool = True
) -> str | None:
    return await _run(lambda: _subsonic_key(user_id, rotate=rotate, create=create))


def _user_by_subsonic_key(key: str) -> str | None:
    if not key:
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT user_id FROM subsonic_keys WHERE api_key = ?", (key,)
        ).fetchone()
        return str(row["user_id"]) if row else None


async def user_by_subsonic_key(key: str) -> str | None:
    return await _run(lambda: _user_by_subsonic_key(key))


def _subsonic_key_record(user_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT api_key, enc_password FROM subsonic_keys WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


async def subsonic_key_record(user_id: str) -> dict[str, Any] | None:
    return await _run(lambda: _subsonic_key_record(user_id))


def _save_subsonic_enc_password(user_id: str, enc_password: str) -> None:
    now = int(time.time())
    with _connect() as conn:
        # Ensure the row exists (api_key is NOT NULL UNIQUE) before setting the
        # encrypted password, so a fresh login always has both.
        conn.execute(
            "INSERT INTO subsonic_keys (user_id, api_key, created_at, enc_password)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET enc_password = excluded.enc_password",
            (user_id, secrets.token_urlsafe(24), now, enc_password),
        )
        conn.commit()


async def save_subsonic_enc_password(user_id: str, enc_password: str) -> None:
    await _run(lambda: _save_subsonic_enc_password(user_id, enc_password))


# --- saved items ------------------------------------------------------------


_STAR_TABLES = {
    "song": ("liked_tracks", "track_id"),
    "artist": ("saved_artists", "artist_id"),
    "album": ("saved_albums", "album_id"),
}


def _upsert_star(kind: str, user_id: str, item_id: str, payload: dict[str, Any]) -> None:
    table, column = _STAR_TABLES[kind]
    now = int(time.time())
    with _connect() as conn:
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (user_id, {column}, payload, starred_at)"
            " VALUES (?, ?, ?, ?)",
            (user_id, item_id, json.dumps(payload, ensure_ascii=False), now),
        )
        conn.commit()


async def upsert_star(kind: str, user_id: str, item_id: str, payload: dict[str, Any]) -> None:
    await _run(lambda: _upsert_star(kind, user_id, item_id, payload))


def _delete_star(kind: str, user_id: str, item_id: str) -> None:
    table, column = _STAR_TABLES[kind]
    with _connect() as conn:
        conn.execute(
            f"DELETE FROM {table} WHERE user_id = ? AND {column} = ?", (user_id, item_id)
        )
        conn.commit()


async def delete_star(kind: str, user_id: str, item_id: str) -> None:
    await _run(lambda: _delete_star(kind, user_id, item_id))


def _list_stars(kind: str, user_id: str) -> list[dict[str, Any]]:
    table, column = _STAR_TABLES[kind]
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT {column} AS item_id, payload, starred_at FROM {table}"
            " WHERE user_id = ? ORDER BY starred_at DESC",
            (user_id,),
        ).fetchall()
    return _starred_payloads(rows)


def _starred_payloads(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    result = []
    for row in rows:
        item = json.loads(row["payload"])
        item["starred"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(row["starred_at"]))
        result.append(item)
    return result


async def list_stars(kind: str, user_id: str) -> list[dict[str, Any]]:
    return await _run(lambda: _list_stars(kind, user_id))


def _album_page(
    user_id: str, kind: str, size: int, offset: int, genre: str
) -> list[dict[str, Any]]:
    order = "starred_at DESC, album_id"
    if kind == "alphabeticalByName":
        order = f"album_sort_key(json_extract(payload, '$.name')), {order}"
    elif kind == "alphabeticalByArtist":
        order = f"album_sort_key(json_extract(payload, '$.artist')), {order}"
    where = "user_id = ?"
    params: list[Any] = [user_id]
    if kind == "byGenre" and genre:
        where += " AND album_sort_key(json_extract(payload, '$.genre')) = ?"
        params.append(genre.lower())
    with _connect() as conn:
        # SQLite's built-in lower() only handles ASCII.
        conn.create_function("album_sort_key", 1, lambda value: str(value or "").lower())
        rows = conn.execute(
            f"SELECT payload, starred_at FROM saved_albums WHERE {where}"
            f" ORDER BY {order} LIMIT ? OFFSET ?", (*params, size, offset),
        ).fetchall()
    return _starred_payloads(rows)


async def album_page(
    user_id: str, kind: str, size: int, offset: int, genre: str
) -> list[dict[str, Any]]:
    return await _run(lambda: _album_page(user_id, kind, size, offset, genre))


# --- playlists --------------------------------------------------------------


def _playlist_row(conn: sqlite3.Connection, playlist_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
    return dict(row) if row else None


def _create_playlist(user: dict[str, Any], name: str, song_ids: list[str]) -> str:
    playlist_id = "pl-" + secrets.token_hex(8)
    now = int(time.time())
    with _connect() as conn:
        conn.execute(
            "INSERT INTO playlists (id, user_id, name, comment, owner, public, created_at, updated_at)"
            " VALUES (?, ?, ?, '', ?, 1, ?, ?)",
            (playlist_id, user["user_id"], name, user["username"], now, now),
        )
        if song_ids:
            _append_items(conn, user["user_id"], playlist_id, song_ids, 0)
        conn.commit()
    return playlist_id


def _append_items(
    conn: sqlite3.Connection, user_id: str, playlist_id: str, song_ids: list[str], position: int
) -> None:
    from providers.meta import get_library_song

    for song_id in song_ids:
        payload = get_library_song(song_id, user_id)
        if not payload:
            continue
        conn.execute(
            "INSERT INTO playlist_items (playlist_id, position, track_id, payload) VALUES (?, ?, ?, ?)",
            (playlist_id, position, song_id, json.dumps(payload, ensure_ascii=False)),
        )
        position += 1


async def create_playlist(user: dict[str, Any], name: str, song_ids: list[str]) -> str:
    return await _run(lambda: _create_playlist(user, name, song_ids))


def _playlists_for(user_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        # Keep metadata and entries in the same snapshot during concurrent edits.
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT * FROM playlists WHERE user_id = ? ORDER BY updated_at DESC, rowid", (user_id,)
        )
        playlists = {row["id"]: dict(row, entry=[]) for row in rows}
        if playlists:
            items = conn.execute(
                "SELECT playlist_id, payload FROM playlist_items"
                " WHERE playlist_id IN (SELECT id FROM playlists WHERE user_id = ?)"
                " ORDER BY playlist_id, position",
                (user_id,),
            )
            for item in items:
                playlists[item["playlist_id"]]["entry"].append(json.loads(item["payload"]))
    return list(playlists.values())


async def playlists_for(user_id: str) -> list[dict[str, Any]]:
    return await _run(lambda: _playlists_for(user_id))


def _playlist_summaries(user_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        # Preserve the full response's int(value or 0) treatment of legacy durations.
        conn.create_function("duration_seconds", 1, lambda value: int(value or 0))
        rows = conn.execute(
            """SELECT p.*, COUNT(i.position) AS songCount,
                      SUM(duration_seconds(json_extract(i.payload, '$.duration'))) AS duration,
                      (SELECT first.payload -> '$.coverArt' FROM playlist_items first
                       WHERE first.playlist_id = p.id ORDER BY first.position LIMIT 1) AS cover_json
               FROM playlists p LEFT JOIN playlist_items i ON i.playlist_id = p.id
               WHERE p.user_id = ? GROUP BY p.id ORDER BY p.updated_at DESC, p.rowid""",
            (user_id,),
        )
        return [dict(row, coverArt=json.loads(row["cover_json"]) if row["cover_json"] else None)
                for row in rows]


async def playlist_summaries(user_id: str) -> list[dict[str, Any]]:
    return await _run(lambda: _playlist_summaries(user_id))


def _playlist_items(playlist_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT payload FROM playlist_items WHERE playlist_id = ? ORDER BY position",
            (playlist_id,),
        ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def _playlist(playlist_id: str, user_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = _playlist_row(conn, playlist_id)
    if row is None or row["user_id"] != user_id:
        return None
    row["entry"] = _playlist_items(playlist_id)
    return row


async def playlist(playlist_id: str, user_id: str) -> dict[str, Any] | None:
    return await _run(lambda: _playlist(playlist_id, user_id))


def _update_playlist(
    playlist_id: str,
    user_id: str,
    *,
    name: str | None,
    comment: str | None,
    public: bool | None,
    add_ids: list[str],
    remove_indexes: list[int],
) -> None:
    with _connect() as conn:
        updated = conn.execute(
            "UPDATE playlists SET updated_at = ?, name = COALESCE(?, name),"
            " comment = COALESCE(?, comment), public = COALESCE(?, public)"
            " WHERE id = ? AND user_id = ?",
            (int(time.time()), name, comment, public, playlist_id, user_id),
        )
        if not updated.rowcount:
            return
        if remove_indexes:
            removed = set(remove_indexes)
            positions = [row[0] for row in conn.execute(
                "SELECT position FROM playlist_items WHERE playlist_id = ? ORDER BY position",
                (playlist_id,),
            )]
            conn.executemany(
                "DELETE FROM playlist_items WHERE playlist_id = ? AND position = ?",
                ((playlist_id, positions[index]) for index in removed if 0 <= index < len(positions)),
            )
            # Compact only moved keys. Left shifts run in ascending order so
            # each destination has been vacated before its unique key is reused.
            remaining = (pos for index, pos in enumerate(positions) if index not in removed)
            shifts = [(new, playlist_id, old) for new, old in enumerate(remaining) if new != old]
            move = "UPDATE playlist_items SET position = ? WHERE playlist_id = ? AND position = ?"
            conn.executemany(move, (shift for shift in shifts if shift[0] < shift[2]))
            # Imported negative positions can also require right shifts.
            conn.executemany(move, (shift for shift in reversed(shifts) if shift[0] > shift[2]))
        if add_ids:
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM playlist_items WHERE playlist_id = ?",
                (playlist_id,),
            ).fetchone()[0]
            _append_items(conn, user_id, playlist_id, add_ids, position)
        conn.commit()


async def update_playlist(
    playlist_id: str,
    user_id: str,
    *,
    name: str | None = None,
    comment: str | None = None,
    public: bool | None = None,
    add_ids: list[str] | None = None,
    remove_indexes: list[int] | None = None,
) -> None:
    await _run(
        lambda: _update_playlist(
            playlist_id,
            user_id,
            name=name,
            comment=comment,
            public=public,
            add_ids=add_ids or [],
            remove_indexes=remove_indexes or [],
        )
    )


def _delete_playlist(playlist_id: str, user_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM playlist_items WHERE playlist_id = ?", (playlist_id,))
        conn.execute(
            "DELETE FROM playlists WHERE id = ? AND user_id = ?", (playlist_id, user_id)
        )
        conn.commit()


async def delete_playlist(playlist_id: str, user_id: str) -> None:
    await _run(lambda: _delete_playlist(playlist_id, user_id))


# --- history / queue --------------------------------------------------------


def _history_add(user_id: str, payload: dict[str, Any], played_at: int | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO play_history (user_id, track_id, payload, played_at) VALUES (?, ?, ?, ?)",
            (user_id, payload.get("id", ""), json.dumps(payload, ensure_ascii=False),
             int(played_at if played_at and played_at > 0 else time.time())),
        )
        conn.commit()


async def history_add(
    user_id: str, payload: dict[str, Any], played_at: int | None = None
) -> None:
    await _run(lambda: _history_add(user_id, payload, played_at))


def _history_list(user_id: str, limit: int, offset: int) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT payload, played_at FROM play_history WHERE user_id = ?"
            " ORDER BY played_at DESC, id DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()
    result = []
    seen: set[str] = set()
    for row in rows:
        payload = json.loads(row["payload"])
        track_id = payload.get("id", "")
        if track_id in seen:
            continue
        seen.add(track_id)
        payload["played"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(row["played_at"]))
        result.append(payload)
    return result


async def history_list(user_id: str, limit: int, offset: int) -> list[dict[str, Any]]:
    return await _run(lambda: _history_list(user_id, limit, offset))


def _history_plays(user_id: str, since: int, limit: int) -> list[tuple[dict[str, Any], int]]:
    """Raw plays (duplicates kept) for building a taste profile, newest first."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT payload, played_at FROM play_history"
            " WHERE user_id = ? AND played_at >= ?"
            " ORDER BY played_at DESC, id DESC LIMIT ?",
            (user_id, since, limit),
        ).fetchall()
    return [(json.loads(row["payload"]), int(row["played_at"])) for row in rows]


async def history_plays(
    user_id: str, since: int, limit: int = 5000
) -> list[tuple[dict[str, Any], int]]:
    return await _run(lambda: _history_plays(user_id, since, limit))


def _save_queue(user_id: str, song_ids: list[str], current: str | None, position: float) -> None:
    from providers.meta import get_library_song, library_song

    known = {song_id: get_library_song(song_id, user_id) for song_id in set(song_ids)}
    missing = {song_id for song_id, song in known.items() if song is None}
    with _connect() as conn:
        if missing:
            # Serialize the read of the prior queue with its replacement. A single JSON
            # parameter works for queues larger than SQLite's bound-variable limit.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""
                WITH wanted(id) AS (SELECT value FROM json_each(:ids))
                SELECT json_extract(e.value, '$.id') AS track_id, e.value AS payload
                  FROM play_queue q, json_each(q.payload) e
                 WHERE q.user_id = :owner AND e.type = 'object' AND track_id IN wanted
                UNION ALL
                SELECT track_id, payload FROM liked_tracks
                 WHERE user_id = :owner AND track_id IN wanted
                UNION ALL
                SELECT i.track_id, i.payload FROM playlists p JOIN playlist_items i ON i.playlist_id = p.id
                 WHERE p.user_id = :owner AND i.track_id IN wanted
                UNION ALL
                SELECT track_id, payload FROM play_history
                 WHERE user_id = :owner AND track_id IN wanted
            """, {"owner": user_id, "ids": json.dumps(list(missing))})
            for track_id, payload in rows:
                if track_id not in missing:
                    continue
                try:
                    song = library_song(json.loads(payload))
                except (ValueError, TypeError):
                    continue
                if song and song["id"] == track_id:
                    known[track_id] = song
                    missing.remove(track_id)
                if not missing:
                    break
            rows.close()
        songs = [known[song_id] for song_id in song_ids if known[song_id] is not None]
        conn.execute(
            "INSERT OR REPLACE INTO play_queue (user_id, payload, current, position, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                user_id,
                json.dumps(songs, ensure_ascii=False),
                current,
                position,
                int(time.time()),
            ),
        )
        conn.commit()


async def save_queue(user_id: str, song_ids: list[str], current: str | None, position: float) -> None:
    await _run(lambda: _save_queue(user_id, song_ids, current, position))


def _get_queue(user_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM play_queue WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    return {
        "entry": json.loads(row["payload"]),
        "current": row["current"],
        "position": float(row["position"] or 0),
    }


async def get_queue(user_id: str) -> dict[str, Any] | None:
    return await _run(lambda: _get_queue(user_id))


def _queue_updated_at(user_id: str) -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT updated_at FROM play_queue WHERE user_id = ?", (user_id,)
        ).fetchone()
        return int(row[0] or 0) if row else 0


async def queue_updated_at(user_id: str) -> int:
    return await _run(lambda: _queue_updated_at(user_id))


# --- playback quality -------------------------------------------------------

DEFAULT_QUALITY = "LOSSLESS"
# HI_RES_LOSSLESS / LOSSLESS / HIGH are asked of the lossless (Eclipse) source, which
# has its own HIGH (AAC); LOW skips that source and streams YouTube through yt-dlp.
QUALITY_VALUES = ("HI_RES_LOSSLESS", "LOSSLESS", "HIGH", "LOW")
YT_ONLY_QUALITY = "LOW"


def _get_quality(user_id: str) -> str:
    with _connect() as conn:
        row = conn.execute(
            "SELECT quality FROM user_prefs WHERE user_id = ?", (user_id,)
        ).fetchone()
    value = str(row["quality"]) if row else DEFAULT_QUALITY
    return value if value in QUALITY_VALUES else DEFAULT_QUALITY


async def get_quality(user_id: str) -> str:
    return await _run(lambda: _get_quality(user_id))


def _set_quality(user_id: str, quality: str) -> str:
    if quality not in QUALITY_VALUES:
        quality = DEFAULT_QUALITY
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_prefs (user_id, quality) VALUES (?, ?)",
            (user_id, quality),
        )
        conn.commit()
    return quality


async def set_quality(user_id: str, quality: str) -> str:
    return await _run(lambda: _set_quality(user_id, quality))


# --- legacy hify accounts (imported once from the old library.db) -----------


def _legacy_user(identifier: str | None, user_id: str | None) -> dict[str, Any] | None:
    with _connect() as conn:
        if user_id:
            row = conn.execute(
                "SELECT * FROM legacy_users WHERE user_id = ?", (user_id,)
            ).fetchone()
        else:
            key = (identifier or "").strip()
            if not key:
                return None
            row = conn.execute(
                "SELECT * FROM legacy_users WHERE username = ?"
                " OR (email <> '' AND email = ?) LIMIT 1",
                (key, key),
            ).fetchone()
    return dict(row) if row else None


async def legacy_user(
    identifier: str | None = None, user_id: str | None = None
) -> dict[str, Any] | None:
    return await _run(lambda: _legacy_user(identifier, user_id))


def _touch_legacy_login(user_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE legacy_users SET last_login_at = ? WHERE user_id = ?",
            (int(time.time()), user_id),
        )
        conn.commit()


async def touch_legacy_login(user_id: str) -> None:
    await _run(lambda: _touch_legacy_login(user_id))


def _legacy_downloads(user_id: str, limit: int) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, user_id, track_id, title, artist, album, file_path,"
            " file_format, bit_rate, sample_rate, bit_depth, source, status, created_at"
            " FROM legacy_downloads WHERE user_id IN (?, '')"
            " ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


async def legacy_downloads(user_id: str, limit: int = 500) -> list[dict[str, Any]]:
    return await _run(lambda: _legacy_downloads(user_id, limit))
