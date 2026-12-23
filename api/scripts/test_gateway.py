from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree as ET

import fastapi
import httpx

import auth
import db
import gateway
from config import settings
from errors import SubsonicError
from main import ViewSuffixMiddleware


def _scrypt_hash(password: str) -> str:
    salt = b"0123456789abcdef"
    derived = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    b64 = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    return f"scrypt$16384$8$1${b64(salt)}${b64(derived)}"


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db_path = root / "music.db"
        self.users_path = root / "db.json"
        self.users_path.write_text(
            json.dumps({"users": [{
                "id": "usr_1", "name": "Tester", "email": "tester@example.com",
                "role": "user", "status": "active", "passwordHash": _scrypt_hash("secret123"),
            }]}),
            encoding="utf-8",
        )
        @contextmanager
        def connect():
            conn = sqlite3.connect(self.db_path, timeout=15)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

        with connect() as conn:
            conn.executescript(db.SCHEMA)

        test_settings = dataclasses.replace(
            settings, netflix_db_path=self.users_path, music_db_path=self.db_path,
            subsonic_password_auth=True, subsonic_secret="gateway-test-secret",
        )
        patches = [
            patch.object(db, "_connect", connect),
            patch("db.settings", test_settings),
            patch("auth.settings", test_settings),
            patch("providers.streaming.settings", test_settings),
            patch.object(auth, "_cache", {"mtime": 0.0, "users": {}, "by_id": {}}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        self.spotify = SimpleNamespace(
            search_all=AsyncMock(return_value=([], [], [], [])),
            search_artists=AsyncMock(return_value=([], False)),
            search_albums=AsyncMock(return_value=([], False)),
            search_tracks=AsyncMock(return_value=([], False)),
            get_playlist=AsyncMock(return_value={}),
        )
        self.ytmusic = SimpleNamespace(search_tracks=AsyncMock(return_value=[]))
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._cover_provider), trust_env=False)
        self.addAsyncCleanup(self.http.aclose)
        self.stream = SimpleNamespace(song_meta=AsyncMock(return_value=None))

        app = fastapi.FastAPI()
        app.state.services = {
            "spotify": self.spotify,
            "ytmusic": self.ytmusic,
            "http": self.http,
            "stream": self.stream,
        }
        app.include_router(gateway.router, prefix="/subsonic")
        app.add_exception_handler(SubsonicError, lambda req, exc: gateway._error(exc, req))
        app.add_middleware(ViewSuffixMiddleware)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

        _, self.token = None, None
        token, user = await auth.login("tester@example.com", "secret123")
        self.token = token
        self.sub_key = await db.subsonic_key(user["id"])

    def _cover_provider(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cover.jpg"):
            return httpx.Response(200, content=b"\xff\xd8\xff", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    async def _get(self, endpoint: str, **params):
        return await self.client.get(
            f"/subsonic/rest/{endpoint}.view",
            params={"apiKey": self.sub_key, "f": "json", **params},
        )

    async def test_standard_auth_methods(self):
        url = "/subsonic/rest/ping.view"
        # apiKey (OpenSubsonic preferred)
        r = await self.client.get(url, params={"apiKey": self.sub_key, "f": "json", "v": "1.16.1", "c": "Symfonium"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["subsonic-response"]["openSubsonic"])
        # Existing web-app bearer session token also works as apiKey.
        r = await self.client.get(url, params={"apiKey": self.token, "f": "json", "u": "me"})
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")
        # u + p (plain and enc:hex)
        for password in (self.sub_key, "enc:" + self.sub_key.encode().hex()):
            r = await self.client.get(url, params={"u": "Tester", "p": password, "f": "json"})
            self.assertEqual(r.json()["subsonic-response"]["status"], "ok")
        # u + t + s (md5(apiKey + salt))
        salt = "abc123"
        token = hashlib.md5((self.sub_key + salt).encode()).hexdigest()
        r = await self.client.get(url, params={"u": "tester@example.com", "t": token, "s": salt, "f": "json"})
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")
        # Conflicting mechanisms -> OpenSubsonic 43
        r = await self.client.get(url, params={"apiKey": self.sub_key, "p": "x", "f": "json"})
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 43)
        # Bad credentials -> 40
        r = await self.client.get(url, params={"u": "Tester", "p": "wrong", "f": "json"})
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 40)

    async def test_real_password_md5_token_auth(self):
        salt = "f00dbeef"
        token = hashlib.md5(("secret123" + salt).encode()).hexdigest()
        r = await self.client.get(
            "/subsonic/rest/ping.view",
            params={"u": "Tester", "t": token, "s": salt, "f": "json"},
        )
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")
        r = await self.client.get(
            "/subsonic/rest/ping.view",
            params={"u": "admin", "t": token, "s": salt, "f": "json"},
        )
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 40)

    async def test_colliding_username_can_sign_in_with_either_account(self):
        import bcrypt

        legacy_hash = bcrypt.hashpw(b"legacyPass", bcrypt.gensalt(rounds=4)).decode()
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO legacy_users (user_id, username, display_name, email, password_hash, role, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'user', ?)",
                ("legacy-1", "Tester", "Tester", "", legacy_hash, 0),
            )
            conn.commit()
        r = await self.client.get(
            "/subsonic/rest/ping.view", params={"u": "Tester", "p": "secret123", "f": "json"}
        )
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")
        r = await self.client.get(
            "/subsonic/rest/getStarred2.view", params={"u": "Tester", "p": "legacyPass", "f": "json"}
        )
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")

    async def test_xml_jsonp_and_default_format(self):
        r = await self.client.get("/subsonic/rest/getMusicFolders.view", params={"apiKey": self.sub_key})
        self.assertTrue(r.headers["content-type"].startswith("text/xml"))
        root = ET.fromstring(r.content)
        self.assertEqual(root.tag, "subsonic-response")
        self.assertEqual(root.attrib["status"], "ok")
        self.assertEqual(root.attrib["openSubsonic"], "true")
        folder = root.find("musicFolders/musicFolder")
        self.assertIsNotNone(folder)
        self.assertEqual(folder.attrib["name"], "hify")

        r = await self.client.get("/subsonic/rest/ping", params={"apiKey": self.sub_key, "f": "jsonp", "callback": "cb"})
        self.assertTrue(r.text.startswith("cb("))
        self.assertIn('"openSubsonic": true', r.text)

    async def test_cover_art_roundtrip_and_resize(self):
        cover = gateway.encode_cover("https://i.scdn.co/image/cover.jpg")
        self.assertEqual(gateway.decode_cover(cover), "https://i.scdn.co/image/cover.jpg")
        self.assertEqual(gateway._resized_cover("https://lh3.googleusercontent.com/a=w800-h800-l90-rj", 150),
                         "https://lh3.googleusercontent.com/a=w150-h150-l90-rj")
        r = await self._get("getCoverArt", id=cover, size=300)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertEqual(r.content, b"\xff\xd8\xff")
        # Unknown / unsafe IDs return a Subsonic error envelope, never a proxy request.
        r = await self._get("getCoverArt", id="not-a-cover")
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 70)
        r = await self._get("getCoverArt", id=gateway.encode_cover("http://127.0.0.1/secret"))
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 70)

    async def test_search3_normalizes_and_merges_youtube(self):
        track = {
            "id": "1234567890123456789012", "name": "Song A",
            "artists": [{"id": "artist1", "name": "Artist A"}],
            "album": {"id": "album1", "name": "Album A", "images": [{"url": "https://i.scdn.co/image/a.jpg"}]},
            "duration_ms": 200000,
        }
        self.spotify.search_all.return_value = (
            [{"id": "artist1", "name": "Artist A", "images": [{"url": "https://i.scdn.co/image/artist.jpg"}]}],
            [{"id": "album1", "name": "Album A", "artist": "Artist A",
              "images": [{"url": "https://i.scdn.co/image/album.jpg"}]}],
            [track],
            [],
        )
        self.ytmusic.search_tracks.return_value = [{
            "videoId": "abcdefghijk", "title": "Song B", "artists": [{"name": "Artist B"}],
            "duration_seconds": 180,
        }]
        r = await self._get("search3", query="something", songCount=2)
        songs = r.json()["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual(len(songs), 2)
        self.assertEqual(songs[0]["parent"], "sl-album1")
        self.assertFalse(songs[0]["isDir"])
        self.assertEqual(songs[0]["mediaType"], "song")
        self.assertEqual(gateway.decode_cover(songs[0]["coverArt"]), "https://i.scdn.co/image/a.jpg")
        self.assertEqual(songs[1]["id"], "yt-abcdefghijk")
        result = r.json()["subsonic-response"]["searchResult3"]
        self.assertEqual(result["artist"][0]["id"], "sa-artist1")
        self.assertEqual(result["artist"][0]["name"], "Artist A")
        self.assertTrue(result["artist"][0]["coverArt"].startswith("ca-"))
        self.assertEqual(result["album"][0]["id"], "sl-album1")
        self.assertTrue(result["album"][0]["coverArt"].startswith("ca-"))

    async def test_search3_always_includes_youtube_results(self):
        track = {
            "id": "1234567890123456789012", "name": "Spotify Song",
            "artists": [{"id": "artist1", "name": "Artist A"}],
            "album": {"id": "album1", "name": "Album A"}, "duration_ms": 180000,
        }
        self.spotify.search_all.return_value = (
            [], [],
            [{**track, "id": f"12345678901234567890{i:02d}", "name": f"Spotify Song {i}"} for i in range(10)],
            [],
        )
        self.ytmusic.search_tracks.return_value = [{
            "videoId": "abcdefghijk", "title": "YouTube Only", "artists": [{"name": "Artist B"}],
            "duration_seconds": 200,
        }]
        r = await self._get("search3", query="test", songCount=6)
        songs = r.json()["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual(len(songs), 6)
        self.assertTrue(any(s["id"].startswith("yt-") for s in songs))
        self.ytmusic.search_tracks.assert_awaited()

    async def test_open_subsonic_extensions_is_public(self):
        r = await self.client.get("/subsonic/rest/getOpenSubsonicExtensions.view?f=json")
        self.assertEqual(r.status_code, 200)
        names = [e["name"] for e in r.json()["subsonic-response"]["openSubsonicExtensions"]]
        self.assertIn("apiKeyAuth", names)
        self.assertIn("transcodeOffset", names)
        r = await self.client.get("/subsonic/rest/ping.view?f=json")
        self.assertEqual(r.json()["subsonic-response"]["error"]["code"], 40)

    async def test_get_artists_library(self):
        artist = {"id": "sa-artist1", "name": "Artist A", "coverArt": "https://i.scdn.co/image/a.jpg"}
        await db.upsert_star("artist", "usr_1", artist["id"], artist)
        r = await self._get("getArtists")
        index = r.json()["subsonic-response"]["artists"]["index"]
        self.assertEqual(index[0]["artist"][0]["name"], "Artist A")
        self.assertTrue(index[0]["artist"][0]["coverArt"].startswith("ca-"))

    async def test_top_songs_by_artist_id(self):
        with patch.object(gateway.core, "get_artist", AsyncMock(
            return_value={"artist": {"id": "sa-artist1", "name": "Artist A"}}
        )), patch.object(gateway.core, "get_top_songs", AsyncMock(
            return_value={"topSongs": {"song": [{"id": "st-1", "title": "Top", "artist": "Artist A"}]}}
        )) as top:
            r = await self._get("getTopSongs", id="sa-artist1")
        self.assertEqual(r.json()["subsonic-response"]["topSongs"]["song"][0]["title"], "Top")
        self.assertEqual(top.await_args.args[0].query_params.get("artist"), "Artist A")

    async def test_scrobble_honours_original_timestamp(self):
        song = {"id": "st-1234567890123456789012", "title": "T", "artist": "A"}
        await db.upsert_star("song", "usr_1", song["id"], song)
        self.stream.song_meta.return_value = song
        import subsonic
        from starlette.requests import Request
        request = Request({
            "type": "http",
            "query_string": b"id=st-1234567890123456789012&submission=true&time=1700000000",
            "app": self.client._transport.app,
        })
        await subsonic.scrobble(request, {"user_id": "usr_1"})
        with db._connect() as conn:
            played = conn.execute("SELECT played_at FROM play_history WHERE user_id='usr_1'").fetchone()[0]
        self.assertEqual(played, 1700000000)

    async def test_child_audio_metadata_fields(self):
        from gateway import _enrich_audio, _song
        song = _song({"id": "st-1234567890123456789012", "title": "T", "artist": "A", "duration": 100})
        self.assertEqual(song["channelCount"], 2)
        self.assertEqual(song["replayGain"]["baseGain"], 0.0)
        _enrich_audio(song, {"st-1234567890123456789012": {
            "size": 1600000, "samplingRate": 96000, "bitDepth": 24,
        }})
        self.assertEqual(song["samplingRate"], 96000)
        self.assertEqual(song["bitDepth"], 24)
        self.assertEqual(song["bitRate"], 128)

    async def test_transcode_to_mp3_and_aac(self):
        from fastapi.responses import StreamingResponse
        from providers.streaming import StreamService

        tone = (Path(__file__).parent / "fixtures" / "test-tone.flac").read_bytes()
        service = StreamService(self.http, self.spotify, self.ytmusic, None)
        for fmt, expected in (("mp3", "audio/mpeg"), ("aac", "audio/aac")):
            async def source():
                yield tone
            with patch.object(service, "_stream_internal", AsyncMock(
                return_value=StreamingResponse(source(), media_type="audio/flac")
            )):
                out = await service.stream("st-123", None, format=fmt, max_bit_rate=128)
            self.assertEqual(out.media_type, expected)
            body = b"".join([chunk async for chunk in out.body_iterator])
            self.assertGreater(len(body), 100)

    async def test_artist_info_has_similar_artists(self):
        self.spotify.search_artists.return_value = (
            [{"id": "artist2", "name": "Similar Artist", "images": [{"url": "https://i.scdn.co/image/b.jpg"}]}],
            False,
        )
        with patch.object(gateway.core, "get_artist", AsyncMock(
            return_value={"artist": {"id": "sa-artist1", "name": "Artist A",
                                    "coverArt": "https://i.scdn.co/image/a.jpg"}}
        )), patch.object(gateway.core, "get_top_songs", AsyncMock(
            return_value={"topSongs": {"song": [{"id": "st-1", "title": "Top", "artist": "Artist A"}]}}
        )):
            r = await self._get("getArtistInfo2", id="sa-artist1", count=5)
        info = r.json()["subsonic-response"]["artistInfo2"]
        self.assertEqual(info["similarArtist"][0]["name"], "Similar Artist")
        self.assertEqual(info["similarSong"][0]["title"], "Top")
        self.assertIn("/subsonic/rest/getCoverArt?", info["largeImageUrl"])
        self.assertIn("id=ca-", info["artistImageUrl"] if "artistImageUrl" in info else info["largeImageUrl"])

    async def test_genres_have_nonzero_counts_and_offset(self):
        import gateway
        gateway._GENRE_COUNTS_CACHE = None
        self.spotify.search_tracks.return_value = (
            [{"id": "t1", "name": "S", "artists": [], "album": {"id": "a1", "name": "A"}}] * 3,
            False,
        )
        r = await self._get("getGenres")
        genres = r.json()["subsonic-response"]["genres"]["genre"]
        self.assertEqual(len(genres), len(gateway._GENRES))
        self.assertTrue(all(g["songCount"] > 0 and g["albumCount"] > 0 for g in genres))
        self.spotify.search_tracks.reset_mock()
        r = await self._get("getSongsByGenre", genre="V-Pop", count=10, offset=5)
        self.assertEqual(r.json()["subsonic-response"]["songsByGenre"]["song"][0]["title"], "S")
        self.assertEqual(self.spotify.search_tracks.await_args.kwargs["offset"], 5)

    async def test_album_list_random_does_not_fail(self):
        self.spotify.search_all.return_value = ([], [], [], [])
        r = await self._get("getAlbumList2", type="random", size=10)
        self.assertEqual(r.json()["subsonic-response"]["status"], "ok")

    async def test_artist_image_url_is_absolute(self):
        with patch.object(gateway.core, "get_artist", AsyncMock(return_value={
            "artist": {"id": "sa-artist1", "name": "Artist A",
                       "coverArt": "https://i.scdn.co/image/a.jpg"}
        })):
            r = await self._get("getArtist", id="sa-artist1")
        artist = r.json()["subsonic-response"]["artist"]
        self.assertTrue(artist["artistImageUrl"].startswith("http"))
        self.assertIn("/subsonic/rest/getCoverArt?", artist["artistImageUrl"])
        self.assertTrue(artist["coverArt"].startswith("ca-"))

    async def test_internet_radio_stations(self):
        r = await self._get("getInternetRadioStations")
        stations = r.json()["subsonic-response"]["internetRadioStations"]["radioStation"]
        ids = [s["id"] for s in stations]
        self.assertIn("vh-top50-vn", ids)
        self.assertIn("vh-discover-weekly", ids)
        self.assertTrue(all("/subsonic/rest/radio/" in s["streamUrl"] for s in stations))

    async def test_empty_query_returns_library_for_offline_sync(self):
        song = {
            "id": "st-1234567890123456789012", "title": "Liked", "artist": "Artist A",
            "duration": 180, "coverArt": "https://i.scdn.co/image/a.jpg",
        }
        await db.upsert_star("song", "usr_1", song["id"], song)
        r = await self._get("search3", query="")
        songs = r.json()["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0]["title"], "Liked")

    async def test_music_folders_indexes_directory_and_virtual_playlists(self):
        r = await self._get("getMusicFolders")
        self.assertEqual(r.json()["subsonic-response"]["musicFolders"]["musicFolder"][0]["id"], 1)
        artist = {"id": "sa-artist1", "name": "Artist A", "coverArt": "https://i.scdn.co/image/a.jpg"}
        await db.upsert_star("artist", "usr_1", artist["id"], artist)
        r = await self._get("getIndexes")
        index = r.json()["subsonic-response"]["indexes"]
        self.assertEqual(index["index"][0]["artist"][0]["name"], "Artist A")
        self.assertTrue(any(s["id"] == "vh-top50-vn" for s in index["shortcut"]))

        song = {"id": "st-1234567890123456789012", "title": "Chart", "artist": "A", "duration": 100}
        with patch.object(gateway.core, "_playlist_songs", AsyncMock(return_value=[song])):
            r = await self._get("getPlaylist", id="vh-top50-vn")
            playlist = r.json()["subsonic-response"]["playlist"]
            self.assertEqual(playlist["name"], "Top 50 · Việt Nam")
            self.assertEqual(playlist["entry"][0]["title"], "Chart")
            r = await self._get("getMusicDirectory", id="vh-top50-vn")
            self.assertEqual(r.json()["subsonic-response"]["directory"]["child"][0]["title"], "Chart")

    async def test_genres_and_playlists_shelves(self):
        r = await self._get("getGenres")
        values = [g["value"] for g in r.json()["subsonic-response"]["genres"]["genre"]]
        self.assertIn("V-Pop", values)
        with patch.object(gateway.core, "_playlist_songs", AsyncMock(return_value=[])), \
             patch.object(gateway.recommend, "discover_songs", AsyncMock(return_value=[])):
            r = await self._get("getPlaylists")
            names = [p["name"] for p in r.json()["subsonic-response"]["playlists"]["playlist"]]
        self.assertIn("Top 50 · Việt Nam", names)
        self.assertIn("Discover Weekly", names)

    async def test_structured_lyrics(self):
        song = {"id": "st-1234567890123456789012", "title": "Song", "artist": "Artist"}
        self.stream.song_meta.return_value = song
        upstream = httpx.Response(200, json={
            "syncedLyrics": "[00:01.50]Hello\n[00:03.00]World",
            "plainLyrics": "Hello\nWorld", "lang": "en",
        })
        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: upstream), trust_env=False
        )
        self.addAsyncCleanup(self.http.aclose)
        self.client._transport.app.state.services["http"] = self.http
        r = await self._get("getLyricsBySongId", id=song["id"])
        lyrics = r.json()["subsonic-response"]["lyricsList"]["structuredLyrics"][0]
        self.assertTrue(lyrics["synced"])
        self.assertEqual(lyrics["line"][0], {"start": 1500, "value": "Hello"})

    async def test_stream_maps_max_bit_rate_to_quality_override(self):
        with patch.object(gateway.core, "stream", AsyncMock(
            return_value=fastapi.Response(content=b"audio", media_type="audio/flac")
        )) as mocked:
            r = await self._get("stream", id="st-1234567890123456789012", maxBitRate=128, timeOffset=12)
            self.assertEqual(r.status_code, 200)
            call = mocked.await_args.args[0]
            self.assertEqual(call.query_params.get("maxBitRate"), "128")
            self.assertEqual(call.query_params.get("time_offset"), "12")


if __name__ == "__main__":
    unittest.main()
