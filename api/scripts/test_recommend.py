from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import recommend  # noqa: E402


def song(title: str, artist: str, song_id: str | None = None) -> dict:
    return {
        "id": song_id or f"yt-{title.lower()}",
        "title": title,
        "artist": artist,
        "displayArtist": artist,
    }


class AffinityTests(unittest.IsolatedAsyncioTestCase):
    async def affinity(self, plays, liked_songs=(), liked_artists=(), liked_albums=()):
        stars = {
            "song": list(liked_songs),
            "artist": list(liked_artists),
            "album": list(liked_albums),
        }

        async def list_stars(kind, _user_id):
            return stars[kind]

        with (
            patch.object(recommend.db, "history_plays", AsyncMock(return_value=plays)),
            patch.object(recommend.db, "list_stars", list_stars),
        ):
            return await recommend._affinity("owner")

    async def test_concurrent_shelves_share_reads_only_within_one_account(self):
        history = AsyncMock(return_value=[])
        stars = AsyncMock(return_value=[])
        with patch.object(recommend.db, "history_plays", history), patch.object(recommend.db, "list_stars", stars):
            profiles = await asyncio.gather(*(recommend._affinity("owner") for _ in range(5)), recommend._affinity("other"))
            self.assertEqual(history.await_count, 2)
            self.assertEqual(stars.await_count, 6)
            self.assertTrue(all(profile is profiles[0] for profile in profiles[:5]))
            self.assertIsNot(profiles[0], profiles[5])
            await recommend._affinity("owner")
            self.assertEqual(history.await_count, 3)

    async def test_recent_plays_outrank_older_ones(self):
        now = int(time.time())
        result = await self.affinity([
            (song("Old", "Band"), now - 120 * 86400),
            (song("Fresh", "Band"), now - 86400),
        ])
        self.assertEqual([s["title"] for s in result.tracks], ["Fresh", "Old"])

    async def test_likes_seed_without_any_play(self):
        result = await self.affinity([], liked_songs=[song("Liked", "Fav")])
        self.assertEqual([s["title"] for s in result.tracks], ["Liked"])
        self.assertIn("fav", result.known_artists)

    async def test_seeds_use_at_most_two_tracks_per_artist(self):
        now = int(time.time())
        plays = [(song(f"Song {i}", "Busy"), now - i) for i in range(6)]
        plays += [(song(f"Other {i}", f"Second {i}"), now - 60 - i) for i in range(3)]
        result = await self.affinity(plays)
        busy = [s for s in result.tracks if s["artist"] == "Busy"]
        self.assertEqual(len(busy), recommend.MAX_PER_ARTIST)
        self.assertEqual(len(result.tracks), recommend.MAX_SEEDS)

    async def test_artist_scores_include_liked_artists(self):
        result = await self.affinity(
            [(song("One", "Quiet"), int(time.time()) - 600)],
            liked_artists=[{"name": "Loud", "id": "sa-loud"}],
        )
        self.assertEqual(result.artists[0], "Loud")


class ShelfBuildTests(unittest.IsolatedAsyncioTestCase):
    async def test_builds_song_artist_and_album_shelves_from_history(self):
        radio = [{
            "videoId": "radio-1",
            "title": "Radio Track",
            "artists": [{"name": "New Band"}],
            "length": "3:20",
            "thumbnails": [{"url": "https://i.ytimg.com/vi/radio-1/hqdefault.jpg", "width": 480}],
        }]
        fake_yt = SimpleNamespace(get_smart_discover=AsyncMock(return_value=radio))
        fake_spotify = SimpleNamespace(
            search_artists=AsyncMock(return_value=([{"id": "sp-1", "name": "New Band", "images": []}], False)),
            get_artist_albums=AsyncMock(return_value=(
                [{"id": "al-1", "name": "First Album", "album_type": "album",
                  "artists": [{"id": "sp-1", "name": "New Band"}]}], False, None,
            )),
        )
        services = {
            "ytmusic": fake_yt,
            "spotify": fake_spotify,
            "stream": SimpleNamespace(song_meta=AsyncMock(return_value=None)),
        }
        now = int(time.time())
        plays = [(song("Seed Song", "Seed Artist", "yt-seed-1"), now - 600)]

        async def list_stars(_kind, _user_id):
            return []

        with (
            patch.object(recommend.db, "history_plays", AsyncMock(return_value=plays)),
            patch.object(recommend.db, "list_stars", list_stars),
        ):
            shelves = await recommend.shelves(services, "owner", refresh=True)

        self.assertEqual([s["kind"] for s in shelves], ["song", "artist", "album"])
        self.assertEqual(shelves[0]["song"][0]["title"], "Radio Track")
        self.assertEqual(shelves[1]["artist"][0]["reason"], "Because you listened to Seed Artist")
        self.assertEqual(shelves[2]["album"][0]["name"], "First Album")
        self.assertEqual(shelves[2]["album"][0]["reason"], "Because you listened to Seed Artist")

    async def test_album_shelf_fills_artist_when_discography_omits_artists(self):
        fake_spotify = SimpleNamespace(
            get_artist_albums=AsyncMock(return_value=(
                [{"id": "al-1", "name": "First Album", "album_type": "album", "artists": []}],
                False,
                None,
            )),
        )
        albums = await recommend._album_shelf(
            {"spotify": fake_spotify},
            [{"id": "sa-sp-1", "name": "New Band", "reason": "Because you listened to Seed Artist"}],
        )
        self.assertEqual(len(albums), 1)
        self.assertEqual(albums[0]["artist"], "New Band")
        self.assertEqual(albums[0]["displayArtist"], "New Band")
        self.assertEqual(albums[0]["artistId"], "sa-sp-1")


class DiscoverWeeklyTests(unittest.IsolatedAsyncioTestCase):
    async def test_mix_is_cached_within_a_week_and_rebuilt_for_the_next(self):
        now = int(time.time())
        plays = [
            (song(f"Song {i}", f"Artist {i}", f"yt-s{i}"), now - i)
            for i in range(8)
        ]
        radio = AsyncMock(return_value=[{
            "videoId": "r1",
            "title": "Radio Track",
            "artists": [{"name": "New Band"}],
            "length": "3:00",
            "thumbnails": [],
        }])
        services = {
            "ytmusic": SimpleNamespace(get_smart_discover=radio),
            "stream": SimpleNamespace(song_meta=AsyncMock(return_value=None)),
        }

        async def list_stars(_kind, _user_id):
            return []

        recommend._WEEK_CACHE.clear()
        with (
            patch.object(recommend.db, "history_plays", AsyncMock(return_value=plays)),
            patch.object(recommend.db, "list_stars", list_stars),
        ):
            with patch.object(recommend, "_week_key", return_value="2026-W49"):
                first = await recommend.discover_songs(services, "owner")
                calls = radio.await_count
                second = await recommend.discover_songs(services, "owner")
            with patch.object(recommend, "_week_key", return_value="2026-W50"):
                await recommend.discover_songs(services, "owner")

        self.assertEqual([s["title"] for s in first], ["Radio Track"])
        self.assertEqual(first, second)
        self.assertEqual(radio.await_count, calls * 2)  # same week: cache; next week: rebuild


class DailyMixTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_mixes_pair_artists_and_cache_their_songs(self):
        now = int(time.time())
        plays = [
            (song(f"Song {name}", name, f"yt-{name}"), now - i)
            for i, name in enumerate(["Alpha", "Bravo", "Charlie", "Delta"])
        ]
        radio = AsyncMock(return_value=[{
            "videoId": "r1",
            "title": "Radio Track",
            "artists": [{"name": "New Band"}],
            "length": "3:00",
            "thumbnails": [],
        }])
        spotify = SimpleNamespace(
            search_artists=AsyncMock(return_value=(
                [{"id": "sp-1", "name": "Artist", "images": [{"url": "https://img.example/a.jpg"}]}],
                False,
            ))
        )
        services = {
            "ytmusic": SimpleNamespace(get_smart_discover=radio),
            "stream": SimpleNamespace(song_meta=AsyncMock(return_value=None)),
            "spotify": spotify,
        }

        async def list_stars(_kind, _user_id):
            return []

        recommend._DAILY_CACHE.clear()
        recommend._CARDS_CACHE.clear()
        recommend._IMG_CACHE.clear()
        with (
            patch.object(recommend.db, "history_plays", AsyncMock(return_value=plays)),
            patch.object(recommend.db, "list_stars", list_stars),
        ):
            cards = await recommend.daily_mixes(services, "owner")
            songs = await recommend.daily_mix_songs(services, "owner", 1)
            calls = radio.await_count
            await recommend.daily_mix_songs(services, "owner", 1)
            missing = await recommend.daily_mix_songs(services, "owner", 99)

        self.assertEqual([m["name"] for m in cards["mix"]], ["Daily Mix 1", "Daily Mix 2"])
        self.assertEqual(cards["mix"][0]["images"], ["https://img.example/a.jpg"] * 2)
        self.assertTrue(cards["discover"]["images"])
        self.assertEqual(len(songs), 1)
        self.assertEqual(radio.await_count, calls)  # same day: cached
        self.assertEqual(missing, [])


class ShelfHelperTests(unittest.TestCase):
    def test_merge_songs_interleaves_seeds_and_drops_duplicates(self):
        a = [song("A1", "One", "yt-a1"), song("A2", "One", "yt-a2")]
        b = [song("B1", "Two", "yt-b1"), song("A1", "One", "yt-a1")]
        merged = recommend._merge_songs([("One", a), ("Two", b)])
        self.assertEqual([s["title"] for s in merged], ["A1", "B1", "A2"])

    def test_artist_candidates_skip_known_artists(self):
        by_seed = [
            ("Seed A", [song("T1", "Known, Fresh")]),
            ("Seed B", [song("T2", "Other")]),
        ]
        picks = recommend._artist_candidates(by_seed, {"known"})
        self.assertEqual(picks, [("Fresh", "Seed A"), ("Other", "Seed B")])


if __name__ == "__main__":
    unittest.main()
