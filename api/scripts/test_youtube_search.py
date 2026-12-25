from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from starlette.requests import Request

import subsonic
from errors import SubsonicError
from providers.meta import get_song
from providers.music_video import MusicVideoService
from providers.streaming import StreamService
from providers.ytmusic_stream_service import StreamInfo, YTMusicStreamService, _YtDlp


VIDEO_ID = "abcdefghijk"


class YouTubeSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.video = {
            "id": VIDEO_ID, "title": "Acoustic session (Official Video)",
            "duration": 215, "channel": "Independent channel",
            "thumbnails": [{"url": "https://images.test/video.jpg"}],
        }
        self.ytmusic = SimpleNamespace(
            search_videos=AsyncMock(return_value=[self.video]),
            search_tracks=AsyncMock(return_value=[]),
        )
        self.spotify = SimpleNamespace(search_all=AsyncMock())

    def request(self, query):
        app = SimpleNamespace(state=SimpleNamespace(services={
            "ytmusic": self.ytmusic, "spotify": self.spotify,
        }))
        return Request({"type": "http", "query_string": query.encode(), "app": app})

    async def test_youtube_is_separate_and_returns_playable_metadata(self):
        result = await subsonic.search3(self.request("query=acoustic&source=youtube&songCount=10"), {})
        payload = json.loads(result.body)["subsonic-response"]["searchResult3"]
        song = payload["song"][0]
        self.assertEqual(song["id"], f"ytv-{VIDEO_ID}")
        self.assertEqual(song["title"], self.video["title"])
        self.assertEqual(song["artist"], self.video["channel"])
        self.assertEqual(song["duration"], 215)
        self.assertEqual(song["coverArt"], self.video["thumbnails"][0]["url"])
        self.assertEqual(get_song(song["id"])["title"], song["title"])
        self.ytmusic.search_videos.assert_awaited_once_with("acoustic", limit=10)
        self.ytmusic.search_tracks.assert_not_awaited()
        self.spotify.search_all.assert_not_awaited()

    async def test_ytmusic_still_uses_music_catalog(self):
        await subsonic.search3(self.request("query=song&source=ytmusic&songCount=10"), {})
        self.ytmusic.search_tracks.assert_awaited_once_with("song", limit=10)
        self.ytmusic.search_videos.assert_not_awaited()

    async def test_empty_and_zero_count_skip_remote_search(self):
        for query in ("source=youtube", "query=song&source=youtube&songCount=0"):
            await subsonic.search3(self.request(query), {})
        self.ytmusic.search_videos.assert_not_awaited()

    async def test_video_result_count_is_bounded(self):
        await subsonic.search3(self.request("query=song&source=youtube&songCount=999&songOffset=-5"), {})
        self.ytmusic.search_videos.assert_awaited_once_with("song", limit=50)

    async def test_offset_selects_requested_page(self):
        self.ytmusic.search_videos.return_value = [dict(self.video, id="00000000000"), self.video]
        result = await subsonic.search3(self.request("query=song&source=youtube&songCount=1&songOffset=1"), {})
        songs = json.loads(result.body)["subsonic-response"]["searchResult3"]["song"]
        self.assertEqual([song["id"] for song in songs], [f"ytv-{VIDEO_ID}"])
        self.ytmusic.search_videos.assert_awaited_once_with("song", limit=2)

    async def test_youtube_playback_bypasses_flac_and_music_matching(self):
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._proxy_yt = AsyncMock(return_value="audio")
        service.song_meta = AsyncMock()
        result = await service.stream(f"ytv-{VIDEO_ID}", "bytes=0-1", "user")
        self.assertEqual(result, "audio")
        service._proxy_yt.assert_awaited_once_with(f"ytv-{VIDEO_ID}", "bytes=0-1")
        service.song_meta.assert_not_awaited()
        service._flac.resolve.assert_not_called()

    async def test_invalid_video_id_is_not_extracted(self):
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._proxy_yt = AsyncMock()
        with self.assertRaises(SubsonicError):
            await service.stream("ytv-bad/id", None)
        service._proxy_yt.assert_not_awaited()

    async def test_video_metadata_can_be_rebuilt_without_music_catalog(self):
        raw = {"videoId": "zyxwvutsrqp", "title": "Rare upload", "artists": [{"name": "Uploader"}]}
        self.ytmusic.video_meta = AsyncMock(return_value=raw)
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        song = await service.song_meta("ytv-zyxwvutsrqp")
        self.assertEqual(song["id"], "ytv-zyxwvutsrqp")
        self.assertEqual(song["artist"], "Uploader")
        self.ytmusic.video_meta.assert_awaited_once_with("zyxwvutsrqp")

    async def test_stream_selects_m4a_for_ios_user_agent(self):
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._proxy_yt = AsyncMock(return_value="audio")
        service.song_meta = AsyncMock()
        ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15"
        result = await service.stream(f"ytv-{VIDEO_ID}", "bytes=0-1", "user", user_agent=ios_ua)
        self.assertEqual(result, "audio")
        service._proxy_yt.assert_awaited_once_with(f"ytv-{VIDEO_ID}", "bytes=0-1", fmt="m4a")

    async def test_stream_selects_m4a_for_ios_user_agent_with_raw_format(self):
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._proxy_yt = AsyncMock(return_value="audio")
        service.song_meta = AsyncMock()
        ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15"
        result = await service.stream(
            f"ytv-{VIDEO_ID}", "bytes=0-1", "user", user_agent=ios_ua, format="raw"
        )
        self.assertEqual(result, "audio")
        service._proxy_yt.assert_awaited_once_with(f"ytv-{VIDEO_ID}", "bytes=0-1", fmt="m4a")

    async def test_stream_skips_dash_flac_on_ios_and_falls_back_to_m4a(self):
        flac = MagicMock()
        flac.resolve = AsyncMock(
            side_effect=[
                MagicMock(
                    url="https://dash.test/manifest.mpd",
                    content_type="audio/flac",
                    is_dash=True,
                    bit_depth=16,
                    sample_rate=44100,
                    recording_key="tidal:1",
                ),
                None,
            ]
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac)
        service._proxy_yt = AsyncMock(return_value="m4a-audio")
        service._proxy_ffmpeg = AsyncMock(return_value="ffmpeg-audio")
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15"
        result = await service.stream(
            f"yt-{VIDEO_ID}", "bytes=0-1", "user", user_agent=ios_ua, quality_override="HI_RES_LOSSLESS"
        )
        self.assertEqual(result, "m4a-audio")
        service._proxy_ffmpeg.assert_not_awaited()
        service._proxy_yt.assert_awaited_once_with(VIDEO_ID, "bytes=0-1", fmt="m4a")

    async def test_stream_uses_high_aac_when_dash_flac_on_ios(self):
        flac = MagicMock()
        flac.resolve = AsyncMock(
            side_effect=[
                MagicMock(
                    url="https://dash.test/manifest.mpd",
                    content_type="audio/flac",
                    is_dash=True,
                    bit_depth=16,
                    sample_rate=44100,
                    recording_key="tidal:1",
                ),
                MagicMock(
                    url="https://aac.test/stream.m4a",
                    content_type="audio/mp4",
                    is_dash=False,
                    bit_depth=None,
                    sample_rate=None,
                    recording_key="tidal:1",
                ),
            ]
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac)
        service._proxy_direct = AsyncMock(return_value="high-aac")
        service._proxy_yt = AsyncMock(return_value="m4a-audio")
        service._proxy_ffmpeg = AsyncMock(return_value="ffmpeg-audio")
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15"
        result = await service.stream(
            f"yt-{VIDEO_ID}", "bytes=0-1", "user", user_agent=ios_ua, quality_override="HI_RES_LOSSLESS"
        )
        self.assertEqual(result, "high-aac")
        service._proxy_ffmpeg.assert_not_awaited()
        service._proxy_yt.assert_not_awaited()
        service._proxy_direct.assert_awaited_once()

    async def test_stream_serves_cached_flac_for_yt_track(self):
        cache = MagicMock()
        cached_entry = MagicMock()
        cache.lookup = AsyncMock(return_value=cached_entry)
        cache.serve = MagicMock(return_value="cached-flac")
        flac = MagicMock()
        flac.resolve = AsyncMock()
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac, cache=cache)
        result = await service.stream(
            f"yt-{VIDEO_ID}", "bytes=0-1", "user", quality_override="HI_RES_LOSSLESS"
        )
        self.assertEqual(result, "cached-flac")
        cache.lookup.assert_awaited_once_with(f"yt-{VIDEO_ID}")
        cache.serve.assert_called_once_with(cached_entry, "bytes=0-1")
        flac.resolve.assert_not_awaited()

    async def test_stream_schedules_dash_cache_while_playing_high_aac_on_ios(self):
        cache = MagicMock()
        cache.lookup = AsyncMock(return_value=None)
        flac = MagicMock()
        flac.resolve = AsyncMock(
            side_effect=[
                MagicMock(
                    url="https://dash.test/manifest.mpd",
                    content_type="audio/flac",
                    is_dash=True,
                    bit_depth=16,
                    sample_rate=44100,
                    recording_key="tidal:1",
                ),
                MagicMock(
                    url="https://aac.test/stream.m4a",
                    content_type="audio/mp4",
                    is_dash=False,
                    bit_depth=None,
                    sample_rate=None,
                    recording_key="tidal:1",
                ),
            ]
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac, cache=cache)
        service._schedule_dash_cache = MagicMock()
        service._proxy_direct = AsyncMock(return_value="high-aac")
        service._proxy_yt = AsyncMock(return_value="m4a-audio")
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        ios_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15"
        result = await service.stream(
            f"yt-{VIDEO_ID}", "bytes=0-1", "user", user_agent=ios_ua, quality_override="HI_RES_LOSSLESS"
        )
        self.assertEqual(result, "high-aac")
        service._schedule_dash_cache.assert_called_once_with(
            f"yt-{VIDEO_ID}", "https://dash.test/manifest.mpd"
        )

    async def test_require_seekable_serves_dash_flac_from_cache_when_ready(self):
        # BitChord seeks with HTTP Range, so a DASH lossless source must come from
        # the local FLAC cache (seekable) once the background download has landed.
        cache = MagicMock()
        cache.lookup = AsyncMock(return_value=None)  # cold at the top-of-function check
        cached_entry = MagicMock()
        cache.serve = MagicMock(return_value="cached-flac")
        flac = MagicMock()
        flac.resolve = AsyncMock(
            return_value=MagicMock(
                url="https://dash.test/manifest.mpd",
                content_type="audio/flac",
                is_dash=True,
                bit_depth=16,
                sample_rate=44100,
                recording_key="tidal:1",
            )
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac, cache=cache)
        service._schedule_dash_cache = MagicMock()
        service._await_dash_cache = AsyncMock(return_value=cached_entry)
        service._proxy_ffmpeg = AsyncMock(return_value="ffmpeg-audio")
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        result = await service.stream(
            "st-1234567890123456789000", "bytes=0-", "user",
            quality_override="LOSSLESS", require_seekable=True,
        )
        self.assertEqual(result, "cached-flac")
        cache.serve.assert_called_once_with(cached_entry, "bytes=0-")
        service._proxy_ffmpeg.assert_not_awaited()

    async def test_require_seekable_falls_back_to_youtube_when_dash_cache_not_ready(self):
        # When the cache is not ready in time, an unseekable DASH remux must not be
        # served to a Range client; it falls back to YouTube, which honours Range.
        cache = MagicMock()
        cache.lookup = AsyncMock(return_value=None)
        flac = MagicMock()
        flac.resolve = AsyncMock(
            return_value=MagicMock(
                url="https://dash.test/manifest.mpd",
                content_type="audio/flac",
                is_dash=True,
                bit_depth=16,
                sample_rate=44100,
                recording_key="tidal:1",
            )
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac, cache=cache)
        service._schedule_dash_cache = MagicMock()
        service._await_dash_cache = AsyncMock(return_value=None)
        service._proxy_ffmpeg = AsyncMock(return_value="ffmpeg-audio")
        service._proxy_yt = AsyncMock(return_value="yt-audio")
        service._search = AsyncMock(return_value=MagicMock(video_id=VIDEO_ID))
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        result = await service.stream(
            "st-1234567890123456789000", "bytes=0-", "user",
            quality_override="LOSSLESS", require_seekable=True,
        )
        self.assertEqual(result, "yt-audio")
        service._proxy_ffmpeg.assert_not_awaited()
        service._proxy_yt.assert_awaited_once()

    async def test_dash_flac_uses_ffmpeg_when_seekability_not_required(self):
        # The web player seeks with timeOffset, so DASH FLAC keeps using the ffmpeg
        # remux (no cache wait) when the client does not require Range seekability.
        cache = MagicMock()
        cache.lookup = AsyncMock(return_value=None)
        flac = MagicMock()
        flac.resolve = AsyncMock(
            return_value=MagicMock(
                url="https://dash.test/manifest.mpd",
                content_type="audio/flac",
                is_dash=True,
                bit_depth=16,
                sample_rate=44100,
                recording_key="tidal:1",
            )
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, flac, cache=cache)
        service._schedule_dash_cache = MagicMock()
        service._proxy_ffmpeg = AsyncMock(return_value="ffmpeg-audio")
        service.song_meta = AsyncMock(
            return_value={"title": "Song", "artist": "Artist", "duration": 200}
        )
        result = await service.stream(
            "st-1234567890123456789000", "bytes=0-", "user", quality_override="LOSSLESS"
        )
        self.assertEqual(result, "ffmpeg-audio")
        service._proxy_ffmpeg.assert_awaited_once()

    async def test_await_dash_cache_returns_cached_file_when_download_completes(self):
        # The real helper: blocks on the background DASH download task, then returns
        # the cached file so a Range client can seek it.
        cache = MagicMock()
        cached_file = MagicMock()
        cache.lookup = AsyncMock(return_value=cached_file)
        service = StreamService(MagicMock(), MagicMock(), MagicMock(), MagicMock(), cache=cache)
        released = asyncio.Event()

        async def download():
            await released.wait()

        service._pending_dash_cache["st-x"] = asyncio.create_task(download())
        waiter = asyncio.create_task(service._await_dash_cache("st-x", timeout=5.0))
        await asyncio.sleep(0.05)
        self.assertFalse(waiter.done(), "should still be waiting for the download")
        released.set()
        self.assertIs(await waiter, cached_file)
        cache.lookup.assert_awaited_once_with("st-x")

    async def test_await_dash_cache_times_out_without_cancelling_the_download(self):
        # A slow download must not be cancelled: it keeps filling the cache for the
        # next play while this request falls back (lookup reports nothing cached).
        cache = MagicMock()
        cache.lookup = AsyncMock(return_value=None)
        service = StreamService(MagicMock(), MagicMock(), MagicMock(), MagicMock(), cache=cache)
        released = asyncio.Event()

        async def download():
            await released.wait()

        task = asyncio.create_task(download())
        service._pending_dash_cache["st-x"] = task
        self.assertIsNone(await service._await_dash_cache("st-x", timeout=0.05))
        self.assertFalse(task.cancelled())
        released.set()
        await asyncio.gather(task, return_exceptions=True)

    async def test_transcode_false_returns_the_source_untouched(self):
        # BitChord's high/low tiers stream YouTube opus directly; re-encoding it
        # would burn CPU and emit Accept-Ranges: none, breaking player seeks.
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._stream_internal = AsyncMock(return_value="yt-opus")
        service._transcode_response = AsyncMock(return_value="opus-reencode")
        result = await service.stream(
            f"yt-{VIDEO_ID}", "bytes=0-", format="opus", transcode=False
        )
        self.assertEqual(result, "yt-opus")
        service._transcode_response.assert_not_awaited()

    async def test_transcode_defaults_to_reencoding(self):
        # OpenSubsonic clients (format=mp3/aac + maxBitRate) still get the transcode.
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        service._stream_internal = AsyncMock(return_value="source")
        service._transcode_response = AsyncMock(return_value="mp3")
        result = await service.stream(f"yt-{VIDEO_ID}", "bytes=0-", format="mp3")
        self.assertEqual(result, "mp3")
        service._transcode_response.assert_awaited_once()

    def test_extract_video_fails_fast_on_bot_check(self):
        """A bot check blocks the IP, so rotating clients only adds latency."""
        seen_clients = []

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                seen_clients.append(
                    self.opts.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client")
                )
                raise RuntimeError("ERROR: [youtube] abc: Sign in to confirm you're not a bot")

        with patch("providers.ytmusic_stream_service.YoutubeDL", FakeYdl):
            with self.assertRaises(RuntimeError):
                _YtDlp.extract_video(VIDEO_ID, fmt="m4a")
        self.assertEqual(seen_clients, [None])

    def test_extract_video_retries_player_clients_on_other_errors(self):
        seen_clients = []

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                client = (
                    self.opts.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client")
                )
                seen_clients.append(client)
                if client is None:
                    raise RuntimeError("connection reset by peer")
                return {
                    "id": VIDEO_ID,
                    "title": "Song",
                    "uploader": "Artist",
                    "duration": 180,
                    "url": "https://audio.test/stream.m4a",
                    "ext": "m4a",
                    "acodec": "mp4a.40.2",
                }

        with patch("providers.ytmusic_stream_service.YoutubeDL", FakeYdl):
            info = _YtDlp.extract_video(VIDEO_ID, fmt="m4a")
        self.assertIsNotNone(info)
        self.assertEqual(info.video_id, VIDEO_ID)
        self.assertEqual(seen_clients, [None, ["android_vr"]])

    async def test_download_selects_m4a_for_ios_user_agent(self):
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "audio/mp4"}
        service._proxy_yt = AsyncMock(return_value=mock_resp)
        ios_ua = "AppleCoreMedia/1.0.0.21E236 (iPad; U; CPU OS 17_4_1 like Mac OS X)"
        await service.download(f"ytv-{VIDEO_ID}", None, user_agent=ios_ua)
        service._proxy_yt.assert_awaited_once_with(f"ytv-{VIDEO_ID}", None, fmt="m4a")
        self.assertIn(".m4a", mock_resp.headers["Content-Disposition"])

    async def test_transport_error_is_retried_before_streaming(self):
        self.ytmusic.proxy_stream = AsyncMock(
            side_effect=[
                httpx.ConnectError("tunnel connection failed"),
                (iter([b"audio"]), {"Content-Type": "audio/webm"}, 200),
            ]
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        with patch("providers.streaming.asyncio.sleep", new=AsyncMock()):
            response = await service.stream(f"ytv-{VIDEO_ID}", None, "user")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.ytmusic.proxy_stream.await_count, 2)

    async def test_persistent_transport_errors_become_subsonic_failure(self):
        self.ytmusic.proxy_stream = AsyncMock(
            side_effect=httpx.ConnectError("tunnel connection failed")
        )
        service = StreamService(MagicMock(), self.spotify, self.ytmusic, MagicMock())
        with patch("providers.streaming.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(SubsonicError) as raised:
                await service.stream(f"ytv-{VIDEO_ID}", None, "user")
        self.assertEqual(raised.exception.code, 70)
        self.assertEqual(self.ytmusic.proxy_stream.await_count, 3)


class YouTubeExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.http = httpx.AsyncClient(trust_env=False)
        self.addAsyncCleanup(self.http.aclose)
        self.service = YTMusicStreamService(self.http)
        self.info = StreamInfo(
            video_id=VIDEO_ID, title="Song (Official Video)", artist="Channel",
            duration_s=215, thumbnail="https://images.test/video.jpg",
            audio_url="https://audio.test/stream", content_type="audio/webm",
            source_title="Song (Official Video)", source_artist="Channel",
        )
        self.service._run_blocking = AsyncMock(return_value=self.info)
        self.service._upgrade_mv_to_audio = AsyncMock(return_value=self.info)

    async def test_original_video_has_separate_cache_and_no_studio_replacement(self):
        original = await self.service._resolve(f"ytv-{VIDEO_ID}", None, None, "opus")
        self.assertEqual(original.video_id, f"ytv-{VIDEO_ID}")
        self.service._run_blocking.assert_awaited_once_with(_YtDlp.extract_video, VIDEO_ID, "opus", what="extraction")
        self.service._upgrade_mv_to_audio.assert_not_awaited()
        await self.service._resolve(f"ytv-{VIDEO_ID}", None, None, "opus")
        self.assertEqual(self.service._run_blocking.await_count, 1)
        await self.service._resolve(VIDEO_ID, None, None, "opus")
        self.assertEqual(self.service._run_blocking.await_count, 2)
        self.service._upgrade_mv_to_audio.assert_awaited_once()

    async def test_general_video_metadata_reuses_original_stream_cache(self):
        raw = await self.service.video_meta(VIDEO_ID)
        self.assertEqual(raw["videoId"], VIDEO_ID)
        self.assertEqual(raw["title"], self.info.title)
        self.assertEqual(raw["duration_seconds"], 215)
        self.service._upgrade_mv_to_audio.assert_not_awaited()

    def test_flat_search_preserves_video_channel_thumbnail(self):
        with patch("providers.ytmusic_stream_service.YoutubeDL") as factory:
            ydl = factory.return_value.__enter__.return_value
            ydl.extract_info.return_value = {"entries": [None, {
                "id": VIDEO_ID, "title": "Rare upload", "uploader": "Uploader",
                "duration": 90, "thumbnails": [{"url": "https://images.test/cover.jpg"}],
            }]}
            videos = _YtDlp.search_videos("rare upload", 10)
            ydl.extract_info.assert_called_once_with("ytsearch10:rare upload", download=False)
            self.assertEqual(videos[0]["channel"], "Uploader")
            self.assertEqual(videos[0]["thumbnails"][0]["url"], "https://images.test/cover.jpg")


class MusicVideoTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_streams_retries_player_clients_on_bot_check(self):
        seen_clients = []

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                client = (
                    self.opts.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client")
                )
                seen_clients.append(client)
                if client is None:
                    raise RuntimeError("ERROR: [youtube] abc: Sign in to confirm you're not a bot")
                return {
                    "duration": 200,
                    "requested_formats": [
                        {"url": "https://video.test/v.mp4", "vcodec": "avc1", "acodec": "none"},
                        {"url": "https://audio.test/a.m4a", "vcodec": "none", "acodec": "mp4a.40.2"},
                    ],
                }

        mv = MusicVideoService(MagicMock(), MagicMock())
        with patch("providers.music_video.YoutubeDL", FakeYdl):
            res = mv._resolve_streams(VIDEO_ID, 720)
        self.assertEqual(res, ("https://video.test/v.mp4", "https://audio.test/a.m4a", 200.0))
        self.assertEqual(seen_clients, [None, ["android_vr"]])


if __name__ == "__main__":
    unittest.main()
