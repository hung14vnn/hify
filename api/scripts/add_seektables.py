"""Add SEEKTABLEs to cached FLAC files so byte-range seeks land on frame boundaries.

CLI around providers.flac_seektable.ensure_seektable: walks the cache DB rows,
injects (or skips) and updates the size column. One-off migration tool — new
files get their SEEKTABLE automatically in FlacCache.record().

Usage (inside the api container or anywhere /flac-cache + the DB are visible):
    python add_seektables.py st-6wCv0m87EJ6kYGUi5c0kbG [--keep-bak]
    python add_seektables.py --all [--limit N] [--keep-bak]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # api root, for `providers`

from providers.flac_seektable import ensure_seektable  # noqa: E402

CACHE_DIR = Path(os.environ.get("FLAC_CACHE_DIR", "/flac-cache"))
DB_PATH = os.environ.get("MUSIC_DB_PATH", "/app/data/music.db")


def db_rows(db_path: str, keys: list[str] | None) -> list[tuple[str, str]]:
    con = sqlite3.connect(db_path)
    try:
        if keys:
            marks = ",".join("?" * len(keys))
            rows = con.execute(
                f"SELECT track_key, rel_path FROM flac_file_cache WHERE track_key IN ({marks})", keys
            ).fetchall()
        else:
            rows = con.execute("SELECT track_key, rel_path FROM flac_file_cache").fetchall()
        return rows
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("keys", nargs="*", help="track keys (st-…/yt-…) to process")
    ap.add_argument("--all", action="store_true", help="process every cached file")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--keep-bak", action="store_true", help="keep a .bak copy next to each file")
    ap.add_argument("--db", default=DB_PATH)
    args = ap.parse_args()

    keys = args.keys or None
    if not args.all and not keys:
        ap.error("give track keys or --all")
    rows = db_rows(args.db, keys)
    if args.limit:
        rows = rows[: args.limit]
    ok = skipped = failed = 0
    for track_key, rel_path in rows:
        path = CACHE_DIR / rel_path
        try:
            if not path.is_file():
                print(f"{track_key}: file missing, skipped")
                skipped += 1
                continue
            before = path.stat().st_size
            result = ensure_seektable(path, keep_bak=args.keep_bak)
            after = path.stat().st_size
            if result.startswith("seektable added"):
                con = sqlite3.connect(args.db)
                try:
                    con.execute("UPDATE flac_file_cache SET size=? WHERE track_key=?", (after, track_key))
                    con.commit()
                finally:
                    con.close()
                ok += 1
            else:
                skipped += 1
            print(f"{track_key}: {result} ({before} -> {after} bytes)")
        except Exception as exc:  # noqa: BLE001 - migration must not die on one file
            failed += 1
            print(f"{track_key}: FAILED {exc!r}", file=sys.stderr)
    print(f"\ndone: {ok} injected, {skipped} skipped, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
