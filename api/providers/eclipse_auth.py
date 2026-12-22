"""Eclipse account session: renews the bearer token via password login.

The token sent to ``/api/addon-access/token`` is a 30-day Eclipse session JWT,
not a refreshable OAuth token. When ``ECLIPSE_EMAIL`` and ``ECLIPSE_PASSWORD``
are configured, we log in again before expiry (or after a 401) and keep the
fresh token in memory so playback never waits for a manual copy-paste.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time

import httpx

from config import settings
from providers import start_lookup

logger = logging.getLogger("music")

_LOGIN_URL = "https://api.eclipsemusic.app/api/auth/mobile/login"
# Renew about a day before expiry so no lookup rides an about-to-expire token.
_EXPIRY_BUFFER_S = 24 * 3600


def jwt_expiry(token: str) -> float | None:
    """Read the `exp` claim of a JWT without checking its signature; None if not a JWT."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if exp else None
    except (IndexError, ValueError, TypeError, binascii.Error):
        return None


def expiry_stamp(expiry: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expiry))


class EclipseAuth:
    def __init__(self, client: httpx.AsyncClient, auth_settings=None) -> None:
        self._http = client
        self._settings = auth_settings if auth_settings is not None else settings
        self._token = ""
        self._pending: dict[str, asyncio.Task[str | None]] = {}

    @property
    def can_renew(self) -> bool:
        return bool(self._settings.eclipse_email and self._settings.eclipse_password)

    def current(self) -> str:
        return self._token or self._settings.eclipse_bearer_token

    async def token(self, *, force: bool = False) -> str | None:
        """Return a usable account token, renewing it via login when needed."""
        token = self.current()
        if not token:
            return None
        exp = jwt_expiry(token)
        if force or (exp is not None and exp <= time.time() + _EXPIRY_BUFFER_S):
            if not self.can_renew:
                if exp is not None and exp <= time.time():
                    logger.warning(
                        "ECLIPSE_BEARER_TOKEN expired at %s; renew it in .env or set "
                        "ECLIPSE_EMAIL/ECLIPSE_PASSWORD for automatic renewal",
                        expiry_stamp(exp),
                    )
                    return None
                return token
            task = self._pending.get("login")
            if task is None:
                task = start_lookup(self._pending, "login", self._login())
            return await asyncio.shield(task)
        return token

    async def _login(self) -> str | None:
        try:
            resp = await self._http.post(
                _LOGIN_URL,
                json={"email": self._settings.eclipse_email, "password": self._settings.eclipse_password},
                timeout=min(self._settings.eclipse_timeout_s, 10.0),
            )
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            token = data.get("token") if resp.status_code == 200 and data.get("success") else None
            if not isinstance(token, str) or not token:
                logger.warning(
                    "Eclipse login failed: %s %s", resp.status_code,
                    data.get("error") or resp.text.strip()[:160],
                )
                return None
            exp = jwt_expiry(token)
            if exp is not None and exp <= time.time() + 60:
                logger.warning("Eclipse login returned an already-expired token")
                return None
            self._token = token
            logger.info(
                "Eclipse account token renewed%s",
                f" (valid until {expiry_stamp(exp)})" if exp else "",
            )
            return token
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Eclipse login error: %s", exc or type(exc).__name__)
            return None
