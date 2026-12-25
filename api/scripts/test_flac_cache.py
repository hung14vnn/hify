from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import fastapi
import httpx
from starlette.requests import Request

from providers.flac_cache import CachedFile, FlacCache, flac_metadata_prefix


def _block(btype: int, last: bool, body: bytes) -> bytes:
    hdr = bytes([(0x80 if last else 0) | btype]) + len(body).to_bytes(3, "big")
    return hdr + body


def build_flac(frames: bytes) -> bytes:
    """Minimal FLAC layout: STREAMINFO, a zero-length PADDING (LAST edge case),
    then pseudo frames."""
    return (
        b"fLaC"
        + _block(0, False, bytes(range(34)))  # STREAMINFO
        + _block(1, True, b"")  # zero-length PADDING, LAST
        + frames
    )


PREFIX = b"fLaC" + _block(0, False, bytes(range(34))) + _block(1, True, b"")


class FlacMetadataPrefixTests(unittest.TestCase):
    def test_parses_blocks_through_last(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.flac"
            path.write_bytes(build_flac(b"F" * 500))
            self.assertEqual(flac_metadata_prefix(path), PREFIX)

    def test_non_flac_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.mp3"
            path.write_bytes(b"ID3" + b"\x00" * 100)
            self.assertEqual(flac_metadata_prefix(path), b"")


class FlacCacheServeRangeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.frames = bytes((i * 7) % 251 for i in range(4096))
        self.blob = build_flac(self.frames)
        self.total = len(self.blob)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "song.flac"
        self.path.write_bytes(self.blob)
        self.cached = CachedFile(path=self.path, sample_rate=44100, bit_depth=16)
        self.cache = FlacCache()

        cache, cached = self.cache, self.cached

        app = fastapi.FastAPI()

        @app.get("/song.flac")
        async def route(request: Request):
            return cache.serve(cached, request.headers.get("range"))

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        self.addAsyncCleanup(self.client.aclose)

    async def test_mid_file_range_is_prefixed_and_honest_about_the_range(self):
        start = len(PREFIX) + 1000
        r = await self.client.get("/song.flac", headers={"Range": f"bytes={start}-"})
        self.assertEqual(r.status_code, 206)
        self.assertTrue(r.content.startswith(PREFIX), "metadata prefix must lead the slice")
        self.assertEqual(r.content[len(PREFIX):], self.blob[start:])
        # Content-Range still describes exactly the requested file range...
        self.assertEqual(r.headers["Content-Range"], f"bytes {start}-{self.total - 1}/{self.total}")
        # ...while Content-Length covers what is actually sent (prefix + slice).
        self.assertEqual(int(r.headers["Content-Length"]), len(PREFIX) + (self.total - start))

    async def test_first_range_is_untouched(self):
        r = await self.client.get("/song.flac", headers={"Range": "bytes=0-"})
        self.assertEqual(r.content, self.blob)
        self.assertEqual(int(r.headers["Content-Length"]), self.total)
        self.assertEqual(r.headers["Content-Range"], f"bytes 0-{self.total - 1}/{self.total}")

    async def test_range_starting_inside_metadata_is_not_duplicated(self):
        r = await self.client.get("/song.flac", headers={"Range": "bytes=10-"})
        self.assertEqual(r.content, self.blob[10:])
        self.assertEqual(int(r.headers["Content-Length"]), self.total - 10)

    async def test_plain_request_serves_the_whole_file(self):
        r = await self.client.get("/song.flac")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, self.blob)

    async def test_unsatisfiable_range_is_416(self):
        r = await self.client.get("/song.flac", headers={"Range": f"bytes={self.total + 5}-"})
        self.assertEqual(r.status_code, 416)


if __name__ == "__main__":
    unittest.main()
