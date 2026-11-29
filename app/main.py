import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.auth import AdminVerifyRateLimiter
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
    application.state.db = active_db
    application.state.event_bus = event_bus
    application.state.crawl_service = crawl_service
    application.state.scheduler = scheduler_mgr
    application.state.enable_scheduler = enable_scheduler
    application.state.admin_rate_limiter = AdminVerifyRateLimiter()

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

        @application.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(str(STATIC_DIR / "index.html"))

    return application


app = create_app()
