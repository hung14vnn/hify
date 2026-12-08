from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

import subsonic
from errors import SubsonicError


def track(track_id="track-a", album_id="album-a"):
    return {
        "id": track_id,
        "name": f"Song {track_id}",
        "artists": [{"id": "artist-a", "name": "Artist"}],
        "duration_ms": 180000,
        "album": {"id": album_id, "name": "New release", "images": []},
    }


def payload(response):
    return json.loads(response.body)["subsonic-response"]


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        subsonic._DISCOVERY_CACHE.clear()
        subsonic._DISCOVERY_LOCKS = {key: asyncio.Lock() for key in subsonic._DISCOVERY_IDS}
        self.spotify = SimpleNamespace(get_playlist=AsyncMock(side_effect=self.playlist))
        self.user = {"user_id": "test-user"}

    async def playlist(self, playlist_id):
        return {"id": playlist_id, "name": "Playlist", "images": [], "_tracks": [track()]}

    def request(self, query=""):
        app = SimpleNamespace(state=SimpleNamespace(services={"spotify": self.spotify}))
        return Request({"type": "http", "query_string": query.encode(), "app": app})

    async def test_top50_and_new_releases_use_regional_playlists(self):
        top = payload(await subsonic.top_50(self.request("region=vn&count=5"), self.user))
        new = payload(await subsonic.new_release_songs(self.request("scope=global"), self.user))
        self.assertEqual(top["top50"]["song"][0]["id"], "st-track-a")
        self.assertEqual(new["newReleaseSongs"]["song"][0]["id"], "st-track-a")
        self.assertIn(subsonic._TOP50_PLAYLISTS["vn"], subsonic._DISCOVERY_CACHE)
        self.assertIn(subsonic._NEW_RELEASE_PLAYLISTS["global"], subsonic._DISCOVERY_CACHE)

    async def test_unknown_scope_falls_back_to_vietnam(self):
        await subsonic.top_50(self.request("region=zz"), self.user)
        await subsonic.new_release_songs(self.request("scope=zz"), self.user)
        self.spotify.get_playlist.assert_any_await(subsonic._TOP50_PLAYLISTS["vn"])
        self.spotify.get_playlist.assert_any_await(subsonic._NEW_RELEASE_PLAYLISTS["vn"])

    async def test_chart_failure_is_empty_not_cached(self):
        self.spotify.get_playlist.side_effect = RuntimeError("unavailable")
        result = payload(await subsonic.new_release_songs(self.request(), self.user))
        self.assertEqual(result["newReleaseSongs"]["song"], [])
        self.assertNotIn(subsonic._NEW_RELEASE_PLAYLISTS["vn"], subsonic._DISCOVERY_CACHE)

    async def test_new_from_artists_route(self):
        albums = [{"id": "sl-a", "name": "Latest"}]
        with patch.object(
            subsonic.recommend, "new_from_artists", new=AsyncMock(return_value=albums)
        ) as builder:
            result = payload(await subsonic.new_from_artists(self.request("count=5"), self.user))
        builder.assert_awaited_once_with({"spotify": self.spotify}, "test-user", 5)
        self.assertEqual(result["newFromArtists"]["album"], albums)

    async def test_popular_playlists_skip_charts_and_allow_partial_failure(self):
        charts = {
            *subsonic._TOP50_PLAYLISTS.values(),
            *subsonic._NEW_RELEASE_PLAYLISTS.values(),
            subsonic._TODAYS_TOP_HITS,
        }
        kept = [pid for pid in subsonic._POPULAR_PLAYLISTS if pid not in charts]
        failing = kept[0]

        async def fetch(playlist_id):
            if playlist_id == failing:
                raise RuntimeError("unavailable")
            return await self.playlist(playlist_id)

        self.spotify.get_playlist.side_effect = fetch
        result = payload(await subsonic.trending_playlists(self.request(), self.user))
        playlists = result["playlists"]["playlist"]
        self.assertEqual(len(playlists), len(kept) - 1)
        requested = {call.args[0] for call in self.spotify.get_playlist.await_args_list}
        self.assertFalse(requested & charts)
        self.assertTrue(all(item["id"].startswith("spotify-playlist-") for item in playlists))
        self.assertTrue(all(item["songCount"] == 1 for item in playlists))

    async def test_discovery_cache_coalesces_and_keeps_tracks(self):
        await asyncio.gather(*(subsonic._discovery_playlist(self.spotify, subsonic._TODAYS_TOP_HITS) for _ in range(3)))
        detail = payload(await subsonic.get_playlist(self.request(f"id=spotify-playlist-{subsonic._TODAYS_TOP_HITS}"), self.user))
        self.assertEqual(detail["playlist"]["entry"][0]["id"], "st-track-a")
        self.spotify.get_playlist.assert_awaited_once()

    async def test_expired_cache_refreshes(self):
        subsonic._DISCOVERY_CACHE[subsonic._TODAYS_TOP_HITS] = (0, {"_tracks": [track("old")]})
        result = await subsonic._discovery_playlist(self.spotify, subsonic._TODAYS_TOP_HITS)
        self.assertEqual(result["_tracks"][0]["id"], "track-a")
        self.spotify.get_playlist.assert_awaited_once()

    async def test_empty_result_is_not_cached(self):
        self.spotify.get_playlist.side_effect = None
        self.spotify.get_playlist.return_value = {"id": subsonic._TODAYS_TOP_HITS, "_tracks": []}
        await subsonic._discovery_playlist(self.spotify, subsonic._TODAYS_TOP_HITS)
        self.assertNotIn(subsonic._TODAYS_TOP_HITS, subsonic._DISCOVERY_CACHE)

    async def test_invalid_catalog_id_is_rejected(self):
        with self.assertRaises(SubsonicError):
            await subsonic.get_playlist(self.request("id=spotify-playlist-invalid"), self.user)
        self.spotify.get_playlist.assert_not_awaited()

    async def test_catalog_failure_returns_subsonic_error(self):
        subsonic._DISCOVERY_CACHE.clear()
        self.spotify.get_playlist.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(SubsonicError, "Spotify playlist is unavailable"):
            await subsonic.get_playlist(self.request(f"id=spotify-playlist-{subsonic._TODAYS_TOP_HITS}"), self.user)

    def test_spotify_description_is_plain_text(self):
        item = {
            "id": "a" * 22,
            "name": "Pop",
            "description": 'Feel Good Pop. Also try <a href="spotify:playlist:x">pop</a>, '
            '<a href="spotify:playlist:y">children\'s</a>',
            "images": [],
        }
        self.assertEqual(
            subsonic._spotify_search_playlist_json(item)["comment"],
            "Feel Good Pop. Also try pop, children's",
        )
        playlist = {"id": "b" * 22, "name": "Mix", "description": "A &amp; B<br>next", "images": []}
        self.assertEqual(subsonic._spotify_playlist_json(playlist)["comment"], "A & B next")

    async def test_playlist_summary_does_not_convert_songs(self):
        playlist = await self.playlist(subsonic._TODAYS_TOP_HITS)
        with patch.object(subsonic, "song_from_spotify") as convert:
            result = subsonic._spotify_playlist_json(playlist)
            convert.assert_not_called()
            self.assertEqual(result["songCount"], 1)
            self.assertEqual(result["duration"], 180)
            self.assertNotIn("entry", result)

    async def test_personal_playlist_retains_owner_scope(self):
        row = {"id": "pl-test", "name": "Mine", "created_at": 1, "updated_at": 1, "entry": []}
        with patch.object(subsonic.db, "playlist", new=AsyncMock(return_value=row)) as lookup:
            result = payload(await subsonic.get_playlist(self.request("id=pl-test"), self.user))
            lookup.assert_awaited_once_with("pl-test", "test-user")
            self.assertEqual(result["playlist"]["name"], "Mine")
        self.spotify.get_playlist.assert_not_awaited()

    async def test_random_songs_samples_discovery_playlists_and_falls_back_to_top50(self):
        async def by_playlist(playlist_id):
            return {"id": playlist_id, "name": "Playlist", "images": [], "_tracks": [track(f"t-{playlist_id}")]}

        self.spotify.get_playlist.side_effect = by_playlist
        result = payload(await subsonic.random_songs(self.request("size=5"), self.user))
        songs = result["randomSongs"]["song"]
        self.assertEqual(len(songs), 3)

        subsonic._DISCOVERY_CACHE.clear()
        self.spotify.get_playlist.side_effect = RuntimeError("unavailable")
        fallback = payload(await subsonic.random_songs(self.request("size=5"), self.user))
        self.assertEqual(fallback["randomSongs"]["song"], [])


if __name__ == "__main__":
    unittest.main()
