from __future__ import annotations

import dataclasses
import time
import unittest
from unittest.mock import AsyncMock, patch

import fastapi
import httpx
from fastapi.responses import StreamingResponse

import bitchord
from config import settings


def spotify_track(i: int) -> dict:
    return {
        "id": f"12345678901234567890{i:02d}",
        "name": f"Song {i}",
        "artists": [{"id": "artist1", "name": "Artist A"}],
        "album": {"id": "album1", "name": "Album A", "images": [{"url": "https://i.scdn.co/image/a.jpg"}]},
        "duration_ms": 200000,
    }


def yt_track(video: str) -> dict:
    return {"videoId": video, "title": f"YT {video}", "artists": [{"name": "Artist B"}], "duration_seconds": 180}


class BitchordAddonTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.spotify = AsyncMock()
        self.spotify.search_all.return_value = ([], [], [spotify_track(i) for i in range(3)], [])
        self.ytmusic = AsyncMock()
        self.ytmusic.search_tracks.return_value = [yt_track("abcdefghijk")]
        self.stream = AsyncMock()
        self.stream.song_meta.return_value = {"suffix": "flac", "title": "Song 0", "artist": "Artist A"}

        async def fake_stream(song_id, range_header, user_id, **kwargs):
            async def body():
                yield b"fLaC" + b"\x00" * 200

            return StreamingResponse(body(), media_type="audio/flac")

        self.stream.stream.side_effect = fake_stream
        self.services = {"spotify": self.spotify, "ytmusic": self.ytmusic, "stream": self.stream}
        bitchord._CODEC_CACHE.clear()

        test_settings = dataclasses.replace(
            settings,
            public_base_url="https://music.example.com/hify-api",
            bitchord_secret="s3cr3t",
        )
        patcher = patch.object(bitchord, "settings", test_settings)
        patcher.start()
        self.addCleanup(patcher.stop)

        app = fastapi.FastAPI()
        app.state.services = self.services
        app.include_router(bitchord.router, prefix="/bitchord")
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    def test_quality_map_pins_lossless_and_forces_youtube(self):
        # lossless must pin LOSSLESS (HI_RES resolves to non-seekable DASH)
        self.assertEqual(bitchord._quality_map("lossless"), ("LOSSLESS", None))
        self.assertEqual(bitchord._quality_map(None), ("LOSSLESS", None))
        self.assertEqual(bitchord._quality_map("high"), ("LOW", "opus"))
        self.assertEqual(bitchord._quality_map("low"), ("LOW", "opus"))

    async def test_manifest_is_public(self):
        # BitChord reads the manifest with the secret already in the pasted URL.
        r = await self.client.get("/bitchord/s3cr3t/manifest.json")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["id"], bitchord.ADDON_ID)
        self.assertIn("search", body["resources"])
        self.assertEqual(body["settings"][0]["options"][0]["value"], "lossless")

    async def test_secret_is_required(self):
        r = await self.client.get("/bitchord/manifest.json")
        self.assertEqual(r.status_code, 404)
        r = await self.client.get("/bitchord/wrong/manifest.json")
        self.assertEqual(r.status_code, 404)
        r = await self.client.get("/bitchord/s3cr3t/manifest.json")
        self.assertEqual(r.status_code, 200)

    async def test_search_returns_spotify_then_youtube(self):
        r = await self.client.get("/bitchord/s3cr3t/search", params={"q": "hello"})
        self.assertEqual(r.status_code, 200)
        tracks = r.json()["tracks"]
        self.assertEqual(len(tracks), 4)  # 3 spotify + 1 youtube
        self.assertTrue(tracks[0]["id"].startswith("st-"))
        self.assertEqual(tracks[0]["audioQuality"], "LOSSLESS")
        self.assertTrue(tracks[0]["artworkURL"].startswith("https://"))
        self.assertTrue(tracks[-1]["id"].startswith("yt-"))
        self.assertEqual(tracks[-1]["audioQuality"], "HIGH")

    async def test_search_empty_query(self):
        r = await self.client.get("/bitchord/s3cr3t/search", params={"q": ""})
        self.assertEqual(r.json()["tracks"], [])

    async def test_stream_returns_signed_media_url(self):
        r = await self.client.get("/bitchord/s3cr3t/stream/st-1234567890123456789000", params={"quality": "lossless"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["url"].startswith("https://music.example.com/hify-api/bitchord/s3cr3t/media/"))
        self.assertIn("exp=", body["url"])
        self.assertIn("sig=", body["url"])
        self.assertEqual(body["codec"], "flac")
        self.assertEqual(body["manifest"], "none")
        self.assertFalse(body["encrypted"])

    async def test_stream_declares_sample_rate_and_bit_depth_from_headers(self):
        # BitChord's pipeline diagnostics read these JSON fields; the streamer
        # reports the real values via X-Audio-* headers on the probed response.
        async def hires_stream(song_id, range_header, user_id, **kwargs):
            async def body():
                yield b"fLaC" + b"\x00" * 200

            return StreamingResponse(
                body(),
                media_type="audio/flac",
                headers={"X-Audio-Sample-Rate": "96000", "X-Audio-Bit-Depth": "24"},
            )

        self.stream.stream.side_effect = hires_stream
        r = await self.client.get(
            "/bitchord/s3cr3t/stream/st-1234567890123456789099", params={"quality": "lossless"}
        )
        body = r.json()
        self.assertEqual(body["codec"], "flac")
        self.assertEqual(body["sampleRate"], 96000)
        self.assertEqual(body["bitDepth"], 24)

    async def test_stream_detects_youtube_fallback_codec(self):
        # A lossless st- track that actually falls back to YouTube must be
        # declared as webm/opus, not flac, or BitChord's decoder fails.
        async def webm_stream(song_id, range_header, user_id, **kwargs):
            async def body():
                yield bytes.fromhex("1a45dfa3") + b"\x00" * 200

            return StreamingResponse(body(), media_type="audio/webm")

        self.stream.stream.side_effect = webm_stream
        r = await self.client.get(
            "/bitchord/s3cr3t/stream/st-1234567890123456789000", params={"quality": "lossless"}
        )
        body = r.json()
        self.assertEqual(body["codec"], "opus")
        self.assertEqual(body["container"], "webm")
        self.assertNotEqual(body["codec"], "flac")

    async def test_media_requires_valid_signature(self):
        # Build a valid signature the same way the addon does.
        track_id = "st-1234567890123456789000"
        exp = int(time.time()) + 600
        sig = bitchord._sign(track_id, exp)
        r = await self.client.get(
            f"/bitchord/s3cr3t/media/{track_id}", params={"exp": exp, "sig": sig, "quality": "lossless"}
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.content.startswith(b"fLaC"))
        # Bad signature and expired signature are refused.
        r = await self.client.get(
            f"/bitchord/s3cr3t/media/{track_id}", params={"exp": exp, "sig": "bad", "quality": "lossless"}
        )
        self.assertEqual(r.status_code, 403)
        past = int(time.time()) - 10
        r = await self.client.get(
            f"/bitchord/s3cr3t/media/{track_id}",
            params={"exp": past, "sig": bitchord._sign(track_id, past), "quality": "lossless"},
        )
        self.assertEqual(r.status_code, 403)

    async def test_media_high_quality_forces_youtube(self):
        track_id = "yt-abcdefghijk"
        exp = int(time.time()) + 600
        sig = bitchord._sign(track_id, exp)
        r = await self.client.get(
            f"/bitchord/s3cr3t/media/{track_id}", params={"exp": exp, "sig": sig, "quality": "high"}
        )
        self.assertEqual(r.status_code, 200)
        kwargs = self.stream.stream.await_args.kwargs
        self.assertEqual(kwargs["quality_override"], "LOW")
        self.assertEqual(kwargs["format"], "opus")
        # YouTube opus must pass through untouched: re-encoding it emits
        # Accept-Ranges: none, which disables seeking in the BitChord player.
        self.assertFalse(kwargs["transcode"])

    async def test_media_requests_seekable_stream_for_range_clients(self):
        # BitChord seeks with HTTP Range, so the media route must ask the streamer
        # for a seekable source: wait for the FLAC cache on DASH lossless instead of
        # handing back an unseekable ffmpeg remux.
        track_id = "st-1234567890123456789000"
        exp = int(time.time()) + 600
        sig = bitchord._sign(track_id, exp)
        r = await self.client.get(
            f"/bitchord/s3cr3t/media/{track_id}", params={"exp": exp, "sig": sig, "quality": "lossless"}
        )
        self.assertEqual(r.status_code, 200)
        kwargs = self.stream.stream.await_args.kwargs
        self.assertTrue(kwargs["require_seekable"])


if __name__ == "__main__":
    unittest.main()
