import hashlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth import AdminVerifyRateLimiter, PublicLookupRateLimiter
from app.bilibili.collectors import CrawlService
from app.config import STATIC_DIR
from app.database import Database, db as default_db
from app.events import LiveEventBus
from app.routers.accounts import router as accounts_router
from app.routers.admin import router as admin_router
from app.routers.dashboard import router as dashboard_router
from app.routers.earnings import router as earnings_router
from app.routers.settings import router as settings_router
from app.routers.video_zone import router as video_zone_router
from app.scheduler import SchedulerManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 28 28' fill='none'>"
    "<rect width='28' height='28' fill='#07090E'/>"
    "<rect x='2.5' y='4.5' width='23' height='19' stroke='#00E5FF' stroke-width='2'/>"
    "<polyline points='5.5,16 9,16 11.2,10.5 14,20 16.8,13 19,16 22.5,16' "
    "stroke='#FF2A7A' stroke-width='2.2' stroke-linecap='square' stroke-linejoin='miter'/>"
    "</svg>"
)


class _StaticCacheHeadersMiddleware(BaseHTTPMiddleware):
    """Attach aggressive immutable caching to versioned /static/*?v=... assets."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/static/") and response.status_code == 200:
            if "cache-control" not in response.headers:
                if request.query_params.get("v"):
                    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                else:
                    response.headers["Cache-Control"] = "public, max-age=3600"
        return response


class _MemoryFileCache:
    """In-memory mtime-validated static file cache to avoid repeated disk I/O on low-RAM hosts."""

    def __init__(self, path: Path, media_type: str) -> None:
        self._path = path
        self._media_type = media_type
        self._mtime_ns: int = -1
        self._size: int = -1
        self._content: bytes = b""
        self._etag: str = ""

    def load(self) -> tuple[bytes, str]:
        stat = self._path.stat()
        if stat.st_mtime_ns != self._mtime_ns or stat.st_size != self._size:
            data = self._path.read_bytes()
            digest = hashlib.blake2b(data, digest_size=12).hexdigest()
            self._content = data
            self._etag = f'W/"{digest}"'
            self._mtime_ns = stat.st_mtime_ns
            self._size = stat.st_size
        return self._content, self._etag

    def build_response(self, request: Request, *, extra_headers: Optional[dict[str, str]] = None) -> Response:
        content, etag = self.load()
        headers = {
            "ETag": etag,
            "Cache-Control": "no-cache",
            "Vary": "Accept-Encoding",
        }
        if extra_headers:
            headers.update(extra_headers)
        inm = request.headers.get("if-none-match", "").strip()
        if inm:
            if inm == "*":
                return Response(status_code=304, headers=headers)
            norm_etag = etag[2:] if etag.startswith("W/") else etag
            for part in inm.split(","):
                cand = part.strip()
                norm_cand = cand[2:] if cand.startswith("W/") else cand
                if cand == etag or norm_cand == norm_etag:
                    return Response(status_code=304, headers=headers)
        return Response(content=content, media_type=self._media_type, headers=headers)


def create_app(
    database: Optional[Database] = None,
    enable_scheduler: bool = True,
) -> FastAPI:
    active_db = database or default_db
    event_bus = LiveEventBus()
    crawl_service = CrawlService(active_db, event_bus=event_bus)
    scheduler_mgr = SchedulerManager(active_db, crawl_service)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if enable_scheduler:
            scheduler_mgr.start()
        try:
            yield
        finally:
            event_bus.close_all()
            scheduler_mgr.shutdown()
            if hasattr(active_db, "close"):
                active_db.close()

    application = FastAPI(
        title="Bilibili Monitor",
        description="每 5 分钟定时监控 B站账号粉丝量与全视频实时在线观看人数",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.add_middleware(_StaticCacheHeadersMiddleware)
    application.add_middleware(GZipMiddleware, minimum_size=512, compresslevel=5)
    application.state.db = active_db
    application.state.event_bus = event_bus
    application.state.crawl_service = crawl_service
    application.state.scheduler = scheduler_mgr
    application.state.enable_scheduler = enable_scheduler
    application.state.admin_rate_limiter = AdminVerifyRateLimiter()
    application.state.zone_lookup_rate_limiter = PublicLookupRateLimiter()

    application.include_router(admin_router)
    application.include_router(accounts_router)
    application.include_router(dashboard_router)
    application.include_router(earnings_router)
    application.include_router(settings_router)
    application.include_router(video_zone_router)

    @application.get("/favicon.ico", include_in_schema=False)
    async def serve_favicon() -> Response:
        return Response(
            content=_FAVICON_SVG,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
        index_cache = _MemoryFileCache(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        sw_cache = _MemoryFileCache(STATIC_DIR / "sw.js", "application/javascript; charset=utf-8")

        @application.get("/", include_in_schema=False)
        async def serve_index(request: Request) -> Response:
            return index_cache.build_response(request)

        @application.get("/sw.js", include_in_schema=False)
        async def serve_service_worker(request: Request) -> Response:
            if not (STATIC_DIR / "sw.js").exists():
                return Response(status_code=404)
            return sw_cache.build_response(
                request,
                extra_headers={"Service-Worker-Allowed": "/"},
            )

    return application


app = create_app()
