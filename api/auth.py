"""Accounts come from the netflix-clone project (read-only).

netflix-clone stores users in ``data/db.json`` with scrypt password hashes
(``scrypt$N$r$p$salt$hash``, base64url) and exposes no token endpoint.
This service reads that file read-only, verifies credentials locally and
issues its own bearer sessions. The netflix user id (``usr_...``) is the
stable key used by every table here, so migrating to a real token later
only replaces this module.

Accounts migrated from the old hify database live in ``legacy_users`` and
keep their bcrypt hashes; both sources are accepted at login.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import unquote_plus
from pathlib import Path
from typing import Any

from fastapi import Request

import db
from config import settings
from errors import SubsonicError

try:  # legacy hify accounts use bcrypt; keep netflix-only deployments working
    import bcrypt
except ImportError:  # pragma: no cover - dependency is declared in requirements
    bcrypt = None  # type: ignore[assignment]

_lock = threading.Lock()
_cache: dict[str, Any] = {"mtime": 0.0, "users": {}, "by_id": {}}


def _b64url(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _cipher_key() -> bytes:
    return hashlib.sha256(f"hify-subsonic:{settings.subsonic_secret}".encode("utf-8")).digest()


def _encrypt_password(password: str) -> str:
    """Encrypt with an HMAC-SHA256 keystream + authentication tag (no extra deps)."""
    key = _cipher_key()
    nonce = secrets.token_bytes(16)
    raw = password.encode("utf-8")
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(raw):
        keystream.extend(hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    cipher = bytes(a ^ b for a, b in zip(raw, keystream))
    tag = hmac.new(key, nonce + cipher, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + cipher).decode("ascii")


def _decrypt_password(blob: str | None) -> str | None:
    if not blob:
        return None
    try:
        data = base64.urlsafe_b64decode(blob.encode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return None
    if len(data) < 32:
        return None
    nonce, tag, cipher = data[:16], data[16:32], data[32:]
    key = _cipher_key()
    if not hmac.compare_digest(tag, hmac.new(key, nonce + cipher, hashlib.sha256).digest()[:16]):
        return None
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(cipher):
        keystream.extend(hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    try:
        return bytes(a ^ b for a, b in zip(cipher, keystream)).decode("utf-8")
    except UnicodeDecodeError:
        return None


def verify_scrypt(password: str, encoded: str) -> bool:
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    _, n, r, p, salt_part, hash_part = parts
    try:
        salt = _b64url(salt_part)
        expected = _b64url(hash_part)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=64 * 1024 * 1024,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


def verify_bcrypt(password: str, encoded: str) -> bool:
    if bcrypt is None or not encoded.startswith(("$2a$", "$2b$", "$2y$")):
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), encoded.encode("utf-8"))
    except ValueError:
        return False


def _load_users() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    path: Path = settings.netflix_db_path
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}, {}
    with _lock:
        if _cache["mtime"] == mtime:
            return _cache["users"], _cache["by_id"]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}, {}
        users = raw.get("users")
        if not isinstance(users, list):
            users = []
        by_email = {
            str(user.get("email", "")).lower(): user
            for user in users
            if isinstance(user, dict) and user.get("email")
        }
        by_id = {
            str(user.get("id")): user
            for user in users
            if isinstance(user, dict) and user.get("id")
        }
        _cache.update(mtime=mtime, users=by_email, by_id=by_id)
        return by_email, by_id


def find_user(identifier: str) -> dict[str, Any] | None:
    by_email, _ = _load_users()
    key = identifier.strip().lower()
    if not key:
        return None
    return by_email.get(key)


def user_by_id(user_id: str) -> dict[str, Any] | None:
    _, by_id = _load_users()
    return by_id.get(user_id)


async def find_by_username_all(identifier: str) -> list[dict[str, Any]]:
    """Resolve a Subsonic `u` parameter against both user databases.

    Names can collide (e.g. netflix `admin` vs legacy hify `admin`): return all
    matching records so credential verification can pick the one whose password
    actually matches, instead of shadowing the legacy account.
    """
    key = unquote_plus(identifier).strip().lower()
    if not key:
        return []
    by_email, by_id = _load_users()
    matches: list[dict[str, Any]] = []
    if key in by_email:
        matches.append(by_email[key])
    else:
        for user in by_id.values():
            if str(user.get("name") or "").strip().lower() == key or str(user.get("id")) == key:
                matches.append(user)
                break
    legacy = await db.legacy_user(identifier=identifier)
    if legacy is not None:
        matches.append(legacy)
    return matches


async def find_by_username(identifier: str) -> dict[str, Any] | None:
    matches = await find_by_username_all(identifier)
    return matches[0] if matches else None


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _public(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(user.get("id")),
        "name": str(user.get("name") or ""),
        "email": str(user.get("email") or ""),
        "role": "admin" if user.get("role") == "admin" else "user",
    }


def _public_legacy(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(user.get("user_id")),
        "name": str(user.get("display_name") or user.get("username") or ""),
        "email": str(user.get("email") or ""),
        "role": "admin" if user.get("role") == "admin" else "user",
    }


async def login(identifier: str, password: str) -> tuple[str, dict[str, Any]]:
    user = find_user(identifier)
    if user is not None and verify_scrypt(password, str(user.get("passwordHash") or "")):
        status = str(user.get("status") or "active")
        if status == "pending":
            raise SubsonicError(40, "This account is waiting for admin approval.")
        if status != "active":
            raise SubsonicError(40, "This account is locked.")
        public = _public(user)
        token = secrets.token_urlsafe(32)
        await db.create_session(hash_token(token), public)
        await db.subsonic_key(public["id"])
        if settings.subsonic_password_auth and settings.subsonic_secret:
            await db.save_subsonic_enc_password(public["id"], _encrypt_password(password))
        return token, public

    # Accounts imported from the old hify database keep their bcrypt hash.
    # Trying both lets a username that exists in both systems pick whichever
    # password the user actually typed.
    legacy = await db.legacy_user(identifier=identifier)
    if legacy is not None and verify_bcrypt(password, str(legacy.get("password_hash") or "")):
        public = _public_legacy(legacy)
        token = secrets.token_urlsafe(32)
        await db.touch_legacy_login(public["id"])
        await db.create_session(hash_token(token), public)
        await db.subsonic_key(public["id"])
        if settings.subsonic_password_auth and settings.subsonic_secret:
            await db.save_subsonic_enc_password(public["id"], _encrypt_password(password))
        return token, public

    raise SubsonicError(40, "Wrong username or password.")


def _token_from_request(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return (request.query_params.get("apiKey") or "").strip()


def _public_session_user(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": str(session["user_id"]),
        "username": str(session["username"]),
        "email": str(session["email"]),
        "role": str(session["role"]),
    }


async def _public_id_user(user_id: str) -> dict[str, Any] | None:
    user = user_by_id(user_id)
    if user is not None:
        if str(user.get("status")) != "active":
            return None
        return {
            "user_id": user_id,
            "username": str(user.get("name") or user.get("email") or ""),
            "email": str(user.get("email") or ""),
            "role": "admin" if user.get("role") == "admin" else "user",
        }
    legacy = await db.legacy_user(user_id=user_id)
    if legacy is None:
        return None
    return {
        "user_id": user_id,
        "username": str(legacy.get("username") or legacy.get("display_name") or ""),
        "email": str(legacy.get("email") or ""),
        "role": str(legacy.get("role") or "user"),
    }


async def _from_api_key(key: str) -> dict[str, Any] | None:
    session = await db.get_session(hash_token(key))
    if session is not None:
        user_id = str(session["user_id"])
        user = user_by_id(user_id)
        if user is not None:
            if str(user.get("status")) != "active":
                await db.delete_session(hash_token(key))
                return None
        elif await db.legacy_user(user_id=user_id) is None:
            await db.delete_session(hash_token(key))
            return None
        return _public_session_user(session)
    # OpenSubsonic clients use the dedicated per-user API key as apiKey, u/p, or u/t/s.
    user_id = await db.user_by_subsonic_key(key)
    return await _public_id_user(user_id) if user_id else None


def _plain_password(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = unquote_plus(raw)
    if value.lower().startswith("enc:"):
        try:
            return bytes.fromhex(value[4:]).decode("utf-8")
        except ValueError:
            return None
    return value


async def _from_credentials(
    username: str, *, password: str | None, token: str | None, salt: str | None
) -> dict[str, Any] | None:
    for record in await find_by_username_all(username):
        user_id = str(record.get("id") or record.get("user_id") or "")
        if not user_id:
            continue
        sub_key = await db.subsonic_key(user_id, create=False)
        real_password: str | None = None
        if settings.subsonic_password_auth and settings.subsonic_secret:
            key_record = await db.subsonic_key_record(user_id)
            if key_record:
                real_password = _decrypt_password(key_record.get("enc_password"))
        if token and salt:
            for secret in (sub_key, real_password):
                if not secret:
                    continue
                expected = hashlib.md5((secret + salt).encode("utf-8")).hexdigest()
                if hmac.compare_digest(expected.lower(), token.lower()):
                    return await _public_id_user(user_id)
            continue
        if password is None:
            continue
        if sub_key and hmac.compare_digest(password, sub_key):
            return await _public_id_user(user_id)
        if real_password and hmac.compare_digest(password, real_password):
            return await _public_id_user(user_id)
        if "passwordHash" in record:
            if verify_scrypt(password, str(record.get("passwordHash") or "")):
                return await _public_id_user(user_id)
        elif "password_hash" in record:
            if verify_bcrypt(password, str(record.get("password_hash") or "")):
                return await _public_id_user(user_id)
    return None


async def current_user(request: Request) -> dict[str, Any]:
    """Accept both hify bearer sessions and standard OpenSubsonic credentials.

    Supported: `apiKey` / `Authorization: Bearer`, `u` + `t` + `s` (token =
    md5(apiKey + salt)), and `u` + `p` (plaintext or `enc:` hex). The `apiKey`
    for third-party clients is available from `/api/v1/auth/subsonic-key`.
    """
    params = request.query_params
    key = _token_from_request(request)
    u = (params.get("u") or "").strip()
    p = _plain_password(params.get("p"))
    t = (params.get("t") or "").strip()
    s = (params.get("s") or "").strip()
    if key:
        # OpenSubsonic apiKeyAuth: apiKey must not be mixed with p/t/s. Keep `u`
        # tolerated because hify's own web player sends `u=me` alongside apiKey.
        if p is not None or t:
            raise SubsonicError(43, "Multiple conflicting authentication mechanisms provided")
        user = await _from_api_key(key)
        if user is not None:
            return user
        raise SubsonicError(40, "Session expired. Sign in again.")
    if u and (p is not None or (t and s)):
        user = await _from_credentials(u, password=p, token=t or None, salt=s or None)
        if user is not None:
            return user
        raise SubsonicError(40, "Wrong username or password.")
    raise SubsonicError(40, "Wrong username or password.")


async def current_user_http(request: Request) -> dict[str, Any]:
    """HTTP-facing variant: raises 401 instead of a Subsonic envelope."""
    from fastapi import HTTPException

    try:
        return await current_user(request)
    except SubsonicError as exc:
        raise HTTPException(status_code=401, detail=exc.message) from exc
