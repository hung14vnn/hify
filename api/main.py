from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import auth
import bitchord
import db
import gateway
from auto_mix import AutoMix
from config import BASE_DIR, settings
from errors import SubsonicError
from karaoke import KaraokeService
from providers.flac_bridge import FlacBridge
from providers.flac_cache import FlacCache
from providers.flac_warmer import FlacWarmer
from providers.music_video import MusicVideoService
from providers.spotapi_client import SpotApiClient
from providers.streaming import StreamService
from providers.ytmusic_stream_service import YTMusicStreamService
from subsonic import router as subsonic_router

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("music")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(db.init_db)
    http = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.http_timeout_s, read=None),
        follow_redirects=False,
        trust_env=False,
        proxy=settings.outbound_proxy or None,
        headers={"User-Agent": "hify/1.0"},
    )
    # Eclipse add-on calls must not ride the YouTube VPN proxy: the add-on is
    # reachable directly and a failing /stream answers in ~0.03s direct vs ~8s proxied.
    flac_http = httpx.AsyncClient(
        timeout=httpx.Timeout(settings.http_timeout_s, read=None),
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "hify/1.0"},
    )
    spotify = SpotApiClient()
    ytmusic = YTMusicStreamService(http)
    flac = FlacBridge(flac_http)
    flac_cache = FlacCache()
    warmer = FlacWarmer(flac_http, flac_cache)
    auto_mix = AutoMix()
    stream_service = StreamService(http, spotify, ytmusic, flac, flac_cache, warmer)
    video = MusicVideoService(stream_service, ytmusic)
    karaoke = KaraokeService(stream_service)
    asyncio.create_task(flac.warm_manifests())
    asyncio.create_task(flac_cache.janitor())
    app.state.services = {
        "http": http,
        "flac_http": flac_http,
        "flac_cache": flac_cache,
        "spotify": spotify,
        "ytmusic": ytmusic,
        "flac": flac,
        "stream": stream_service,
        "video": video,
        "karaoke": karaoke,
        "auto_mix": auto_mix,
    }
    logger.info(
        "ready: db=%s netflix_db=%s flac_addons=%d proxy=%s",
        settings.music_db_path,
        settings.netflix_db_path,
        len(settings.eclipse_addons),
        "on" if settings.outbound_proxy else "off",
    )
    try:
        yield
    finally:
        await karaoke.close()
        await auto_mix.close()
        await spotify.close()
        await flac_http.aclose()
        await http.aclose()


class ViewSuffixMiddleware:
    """Accept the `.view` suffix that legacy Subsonic clients append to endpoints."""

    def __init__(self, application) -> None:
        self.application = application

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path.startswith("/rest/") and path.endswith(".view"):
                scope = dict(scope, path=path[:-5])
        await self.application(scope, receive, send)


class InternalErrorGuard:
    """Answer unhandled errors with a JSON 500 *inside* the CORS layer.

    Starlette raises its own 500 from ServerErrorMiddleware, which sits outside
    CORSMiddleware: the browser then reports a CORS failure and hides the real
    status. Sitting inside CORS keeps the headers on the error response.
    """

    def __init__(self, application) -> None:
        self.application = application

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        started = False

        async def tracked(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.application(scope, receive, tracked)
        except Exception:
            logger.exception("unhandled error on %s", scope.get("path"))
            if started:
                raise
            body = (
                b'{"subsonic-response":{"status":"failed","version":"1.16.1",'
                b'"error":{"code":0,"message":"Internal error"}}}'
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})


app = FastAPI(title="hify", version="1.0.0", lifespan=lifespan)
app.add_middleware(ViewSuffixMiddleware)
app.add_middleware(InternalErrorGuard)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin for origin in settings.cors_origins if origin != "*"],
    allow_origin_regex=r"https?://[^/]+" if "*" in settings.cors_origins else None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(SubsonicError)
async def subsonic_error(request: Request, exc: SubsonicError) -> Response:
    if request.url.path.startswith(("/subsonic/", "/gateway/")):
        return gateway._error(exc, request)
    payload = {
        "subsonic-response": {
            "status": "failed",
            "version": "1.16.1",
            "error": {"code": exc.code, "message": exc.message},
        }
    }
    return JSONResponse(payload)


app.include_router(subsonic_router, prefix="/rest")
# OpenSubsonic gateway: /subsonic/rest/<endpoint> (or /subsonic/<endpoint>).
app.include_router(gateway.router, prefix="/subsonic")
app.include_router(gateway.router, prefix="/gateway")
# Also serve the gateway at /rest so clients configured without the /subsonic
# prefix reach every OpenSubsonic endpoint. The native router above is registered
# first, so the web app's existing /rest endpoints keep their own handlers.
app.include_router(gateway.router, prefix="/rest")
# BitChord addon bridge: /bitchord[/secret]/manifest.json|search|stream/{id}|media/{id}.
app.include_router(bitchord.router, prefix="/bitchord")


@app.get("/health")
async def health() -> dict[str, object]:
    return {
        "status": "ok",
        "flac": bool(settings.eclipse_addons),
    }


@app.post("/api/v1/auth/login")
async def login(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    identifier = str(body.get("identifier") or body.get("username") or "").strip()
    password = str(body.get("password") or "")
    try:
        token, user = await auth.login(identifier, password)
    except SubsonicError as exc:
        raise HTTPException(status_code=401, detail=exc.message) from exc
    key = await db.subsonic_key(user["id"])
    return JSONResponse({"token": token, "subsonicApiKey": key, "user": user})


@app.get("/api/v1/auth/subsonic-key")
async def get_subsonic_key(user=Depends(auth.current_user_http)) -> JSONResponse:
    """API key for OpenSubsonic clients (use as apiKey, u/p, or u/t/s)."""
    return JSONResponse({"apiKey": await db.subsonic_key(user["user_id"])})


@app.post("/api/v1/auth/subsonic-key")
async def rotate_subsonic_key(user=Depends(auth.current_user_http)) -> JSONResponse:
    return JSONResponse({"apiKey": await db.subsonic_key(user["user_id"], rotate=True)})


@app.get("/api/v1/auth/me")
async def me(user=Depends(auth.current_user_http)) -> JSONResponse:
    return JSONResponse({"user": user})


@app.post("/api/v1/auth/logout")
async def logout(request: Request) -> JSONResponse:
    token = auth._token_from_request(request)
    if token:
        await db.delete_session(auth.hash_token(token))
    return JSONResponse({"status": "ok"})


# --- playback quality -------------------------------------------------------


@app.get("/api/v1/quality")
async def get_quality(request: Request, user=Depends(auth.current_user_http)) -> JSONResponse:
    value = await db.get_quality(user["user_id"])
    return JSONResponse({"quality": value, "options": list(db.QUALITY_VALUES)})


@app.post("/api/v1/quality")
async def set_quality(request: Request, user=Depends(auth.current_user_http)) -> JSONResponse:
    value = request.query_params.get("value") or ""
    if value not in db.QUALITY_VALUES:
        raise HTTPException(status_code=400, detail="Unknown quality")
    saved = await db.set_quality(user["user_id"], value)
    return JSONResponse({"quality": saved, "options": list(db.QUALITY_VALUES)})


@app.get("/api/v1/downloads")
async def downloads(user=Depends(auth.current_user_http)) -> JSONResponse:
    """Downloaded-library metadata imported from the old hify database."""
    return JSONResponse({"downloads": await db.legacy_downloads(user["user_id"])})


# --- static player ----------------------------------------------------------

_build = BASE_DIR / "web" / "dist"
if _build.is_dir():
    app.mount("/", StaticFiles(directory=str(_build), html=True), name="web")
