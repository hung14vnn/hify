# hify

## Layout

```
api/   FastAPI: Subsonic-compatible /rest, auth, SQLite, providers
web/   SvelteKit player (copied from the hify player, slimmed)
data/  music.db (sessions, likes, playlists, history)
```

## Run

```bash
# backend (Python 3.12+; the hify venv also works)
cd api
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt   # Windows
uvicorn main:app --host 127.0.0.1 --port 8089

# player (dev, proxies /rest and /api to :8089)
cd web
npm install
npm run dev         # http://127.0.0.1:5180
```

Production: `cd web && npm run build`. The committed `web/.env.production` points the
player at `https://music.hungtp.ninja/hify-api`; override it with
`PUBLIC_API_BASE=https://api.example.com npm run build` when hosting elsewhere.
The backend can also serve `web/dist` at `/` on the same origin as `/rest`.

## Configuration

Copy `.env.example` to `.env` in the repo root.

- `NETFLIX_DB_PATH` — read-only `data/db.json` of GroupCalendarCompanion. Login
  verifies the scrypt hash and `status == active`; accounts stay owned by that app.
- `ECLIPSE_ADDON_URLS` — comma-separated personal Eclipse Music add-on URLs
  (with or without `/manifest.json`). Several are tried in order; only direct FLAC
  URLs are used (HLS/DASH is rejected because the player is a plain `<audio>`).
- `OUTBOUND_PROXY` — optional HTTP CONNECT proxy for YouTube. On a datacenter IP the
  API can point this at a proxy running inside a VPN namespace so yt-dlp and the
  audio proxy both leave from the VPN address.

## Accounts and data

- Sessions live in `data/music.db`; the netflix-clone database is never written.
- Every row is keyed by the `usr_…` id from that database, so a future move to JWT
  or SSO only replaces `api/auth.py`.
- Accounts imported from the old hify database live in `legacy_users` and verify
  their original bcrypt hashes, so the old username/password keeps working.
- Library = saved artists, liked songs, playlists and play history. Audio is always
  resolved at play time.

## Migrating the old hify library

`api/scripts/migrate_hify.py` imports users, playlists, per-user assigned
tracks (as starred songs), play history and downloaded-library metadata from the
old `cache/library.db`. Local tracks are resolved to Spotify or YouTube Music ids;
a per-user `Downloaded (old hify)` playlist holds the shared library, and the
`legacy_downloads` table keeps file paths and quality data.

```bash
cd api
python scripts/migrate_hify.py --old-db ../legacy/library.db --dry-run
python scripts/migrate_hify.py --old-db ../legacy/library.db
```

The script snapshots the old database, caches resolution results and writes a JSON
report with unmatched tracks. Re-running replaces the imported playlists and adds
missing history/starred rows without touching new plays or stars.

## App endpoints (Subsonic subset the player uses)

`ping`, `getUser`, `search3`, `searchSpotifyTracks`, `stream`, `getArtist`,
`getAlbum`, `getArtists`, `getTopSongs`, `getStarred2`, `star`, `unstar`,
`getPlaylists`, `getPlaylist`, `createPlaylist`, `updatePlaylist`,
`deletePlaylist`, `getPlayQueue`, `savePlayQueue`, `getRecentlyPlayedSongs`,
`getTodaysHits`, `getTrendingSongs`, `getRandomSongs`, `getLyrics`, `scrobble`,
`getRecommendations`, `getForYouRadios`, `getDiscoverWeekly`, `getDailyMixes`,
`getDailyMix`, `getAlbumList2`, `getScanStatus`.

Recommendation shelves (Made for You, artists and albums) are built from the
user's own play history and likes; no external taste service is used.

Custom: `/api/v1/auth/{login,me,logout}`.

## OpenSubsonic gateway (third-party clients)

`/rest` is optimized for the web player (bearer token, direct CDN artwork). For
standard OpenSubsonic clients (Symfonium, DSub, Feishin, Substreamer, ...), use
the gateway mount at **`/subsonic`** (alias `/gateway`):

- Server URL: `https://music.hungtp.ninja/hify-api/subsonic`
  (clients append `/rest/<endpoint>.view` themselves; `/subsonic/<endpoint>` also works).
- Get the client API key: `POST /api/v1/auth/login` returns `subsonicApiKey`, or
  `GET /api/v1/auth/subsonic-key` with your bearer token (`POST` rotates it).
- Authentication: `apiKey=<key>` (recommended), `u=<username or email>&p=<key>`
  (plain or `enc:<hex>`), or `u=<username or email>&s=<salt>&t=md5(key + salt)`.
  Web-app bearer tokens are also accepted as `apiKey` for backwards compatibility.
- To let clients sign in with the **real account password** even over MD5 token
  auth (`u/t/s`, e.g. Musly), set `SUBSONIC_PASSWORD_AUTH=1` and a random
  `SUBSONIC_SECRET=...` in `.env`. The password is then cached encrypted at web
  login (HMAC-SHA256 keystream + tag, key derived from `SUBSONIC_SECRET`) so the
  gateway can verify `md5(password + salt)`. Rotate the secret to invalidate all
  cached passwords. Default is off.

The gateway translates the web app's catalog into OpenSubsonic endpoints:

| Web app experience | Gateway endpoints |
| --- | --- |
| Spotify + YouTube Music search | `search3` (merged, paged, `query=""` returns the library), `search2`/`search` |
| Home charts / New Music Friday | `getPlaylists` + `getPlaylist` (`vh-top50-vn`, `vh-top50-global`, `vh-new-vn`, `vh-new-global`) |
| Discover Weekly, Daily Mixes, Radio, editorial playlists | `getPlaylists`, `getPlaylist`, `getMusicDirectory` |
| Library (liked songs/artists/albums, history) | `getStarred2`, `getIndexes`, `getAlbumList2`, `getRecentlyPlayedSongs` |
| Genres | `getGenres`, `getSongsByGenre` (Spotify-backed) |
| Internet radio (charts, mixes, artist radios) | `getInternetRadioStations` → `/subsonic/rest/radio/<playlist_id>` (continuous stream) |
| Synced/plain lyrics (LRCLIB) | `getLyrics`, `getLyricsBySongId` |
| FLAC / YouTube playback, quality & seeking | `stream` (`maxBitRate`, `timeOffset`, `format`, HTTP Range), `download` |
| Remote cover art (with `size` resizing) | `getCoverArt` (opaque `ca-…` IDs) |

Responses support `f=json`, `f=xml` (default per spec) and `f=jsonp`, with
`openSubsonic: true`, and `.view` suffixes are accepted. `maxBitRate <= 160`
selects the lighter YouTube source; higher/unset uses the user's saved FLAC
quality from the web app. `getOpenSubsonicExtensions` is public and advertises
`apiKeyAuth`, `transcodeOffset` and `topSongsByArtistId`; `stream` transcodes to
`mp3`/`aac`/`opus` via ffmpeg when `format` is requested (honouring `maxBitRate`),
and songs carry `replayGain` (neutral gain), `channelCount` plus real
`size`/`bitRate`/`samplingRate`/`bitDepth` for FLAC-cached tracks.
Tests: `python -m pytest scripts/test_gateway.py`.

## Diagnostics

```bash
python api/scripts/smoke.py admin admin1   # login, search, stream, likes, playlists, queue
python api/scripts/range_probe.py          # Range behaviour (bytes=0- is bounded for YouTube)
```

To exercise the FLAC path without a real add-on, start the fake add-on and point the
backend at it (it serves an 8 s FLAC through `stream/t1`):

```bash
python api/scripts/fake_addon.py
ECLIPSE_ADDON_URLS=http://127.0.0.1:8090 ALLOW_PRIVATE_STREAM_HOSTS=true \
  uvicorn main:app --port 8089
python api/scripts/range_probe.py          # now answers audio/flac
```

