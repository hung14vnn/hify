from __future__ import annotations

import asyncio
import base64
import json
import time
import unittest
from collections import Counter
from dataclasses import replace
from unittest.mock import patch

import httpx

from config import settings
from providers import eclipse_auth, flac_bridge
from providers.eclipse_auth import EclipseAuth, jwt_expiry
from providers.flac_bridge import FlacBridge


def make_jwt(offset_s: float) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(time.time() + offset_s)}).encode()
    ).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.sig"


class EclipseAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = Counter()
        self.expired = make_jwt(-3600)
        self.fresh = make_jwt(30 * 86400)
        self.login_status = 200
        self.login_token = self.fresh

    def provider(self, request: httpx.Request) -> httpx.Response:
        self.calls[request.url.path] += 1
        if request.url.path == "/api/auth/mobile/login":
            body = json.loads(request.content)
            if body["email"] != "user@example.com" or body["password"] != "secret":
                return httpx.Response(200, json={"success": False, "error": "Invalid credentials"})
            if self.login_status != 200:
                return httpx.Response(self.login_status, json={"detail": "error"})
            return httpx.Response(200, json={"success": True, "token": self.login_token})
        if request.url.path == "/api/addon-access/token":
            if request.headers.get("Authorization") != f"Bearer {self.fresh}":
                return httpx.Response(401, json={"detail": "Token expired"})
            return httpx.Response(200, json={"token": "ea1.access.sig", "expiresIn": 300})
        self.fail(f"Unexpected request to {request.url.path}")

    def use_settings(self, *, token: str, renew: bool, password: str = "secret"):
        test_settings = replace(
            settings,
            eclipse_bearer_token=token,
            eclipse_email="user@example.com" if renew else "",
            eclipse_password=password if renew else "",
        )
        return patch.object(eclipse_auth, "settings", test_settings)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.provider))

    async def test_expired_token_without_credentials_returns_none(self):
        with self.use_settings(token=self.expired, renew=False):
            async with self.client() as client:
                self.assertIsNone(await EclipseAuth(client).token())
        self.assertEqual(self.calls["/api/auth/mobile/login"], 0)

    async def test_expired_token_renews_via_login_once(self):
        with self.use_settings(token=self.expired, renew=True):
            async with self.client() as client:
                auth = EclipseAuth(client)
                tokens = await asyncio.gather(*(auth.token() for _ in range(3)))
                self.assertEqual(tokens, [self.fresh] * 3)
                self.assertEqual(await auth.token(), self.fresh)
        self.assertEqual(self.calls["/api/auth/mobile/login"], 1)

    async def test_valid_token_does_not_login(self):
        with self.use_settings(token=self.fresh, renew=True):
            async with self.client() as client:
                self.assertEqual(await EclipseAuth(client).token(), self.fresh)
        self.assertEqual(self.calls["/api/auth/mobile/login"], 0)

    async def test_401_from_token_endpoint_forces_relogin_and_retries(self):
        with self.use_settings(token=self.expired, renew=True) as auth_settings:
            with patch.object(flac_bridge, "settings", auth_settings):
                async with self.client() as client:
                    bridge = FlacBridge(client)
                    access = await bridge._request_token("com.example.addon")
                    self.assertEqual(access, "ea1.access.sig")
        self.assertEqual(self.calls["/api/auth/mobile/login"], 1)
        self.assertEqual(self.calls["/api/addon-access/token"], 1)

    async def test_invalid_credentials_fail_cleanly(self):
        with self.use_settings(token=self.expired, renew=True, password="wrong"):
            async with self.client() as client:
                self.assertIsNone(await EclipseAuth(client).token())
        self.assertEqual(self.calls["/api/auth/mobile/login"], 1)

    def test_jwt_expiry_helper(self):
        self.assertIsNotNone(jwt_expiry(self.fresh))
        self.assertIsNone(jwt_expiry("fixture"))


if __name__ == "__main__":
    unittest.main()
