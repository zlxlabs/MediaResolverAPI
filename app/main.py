"""
MediaResolverAPI - Social media URL to direct download link resolver.

FastAPI application entry point.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import anyio

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from .core.config import settings
from .core import database
from .core.logging import setup_logging
from .observability import init_observability
from .api.resolve import get_translation_service, router as resolve_router
from .api.dashboard import router as dashboard_router
from .api.stream import router as stream_router
from .services.translation.openai import probe_translation_upstream

# Initialize observability (GlitchTip/Sentry) as early as possible. Fail-open.
init_observability()


_CLEANUP_INTERVAL_SECONDS = 3600.0


def _cleanup_expired_data():
    """Clean up expired cache and old usage logs."""
    from .models.usage_log import UsageLog
    from .models.video_cache import VideoCache

    with database.session_scope() as db:
        now = datetime.now(timezone.utc)
        expired = (
            db.query(VideoCache)
            .filter(VideoCache.expires_at < now)
            .delete(synchronize_session=False)
        )
        if expired:
            logger.info(f"Cleaned up {expired} expired cache entries")

        cutoff = now - timedelta(days=settings.USAGE_LOG_RETENTION_DAYS)
        old_logs = (
            db.query(UsageLog)
            .filter(UsageLog.created_at < cutoff)
            .delete(synchronize_session=False)
        )
        if old_logs:
            logger.info(f"Cleaned up {old_logs} old usage log entries")


async def _periodic_cleanup_loop(interval_seconds: Optional[float] = None) -> None:
    """后台周期清理过期缓存与超保留期用量日志，异常记 warning 后继续下轮。"""
    while True:
        interval = (
            _CLEANUP_INTERVAL_SECONDS
            if interval_seconds is None
            else interval_seconds
        )
        await asyncio.sleep(interval)
        try:
            await anyio.to_thread.run_sync(_cleanup_expired_data)
        except Exception as exc:
            logger.warning(
                "PERIODIC-CLEANUP-FAILED err_type={}: {}",
                type(exc).__name__,
                exc,
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan: startup and shutdown."""
    # Startup
    setup_logging()
    logger.info(
        f"Starting {settings.APP_NAME} v{settings.APP_VERSION} ({settings.GIT_SHA})"
    )
    if not (settings.PUBLIC_BASE_URL or "").strip():
        # PUBLIC-BASE-URL-MISSING: 留空不得静默按请求 Host 推导（#85）；
        # 本地开发须显式 PUBLIC_BASE_URL=auto，生产填合法公开基址。
        raise RuntimeError(
            "PUBLIC-BASE-URL-MISSING: PUBLIC_BASE_URL is empty; "
            "set an explicit http(s)://host[:port] or PUBLIC_BASE_URL=auto for local development"
        )
    database.init_db()
    logger.info("Database initialized")
    try:
        await anyio.to_thread.run_sync(_cleanup_expired_data)
    except Exception as exc:
        logger.warning(
            "Startup cleanup failed (non-fatal) err_type={}: {}",
            type(exc).__name__,
            exc,
        )
    cleanup_task = asyncio.create_task(_periodic_cleanup_loop())
    try:
        if settings.TRANSLATION_STARTUP_PROBE:
            translation_service = get_translation_service()
            try:
                await probe_translation_upstream(translation_service)
            except Exception as exc:
                translation_service.open_circuit(type(exc).__name__)
                logger.warning(
                    "翻译启动探测异常，已打开熔断: {}", type(exc).__name__
                )
        yield
    finally:
        # Shutdown
        logger.info("Shutting down")
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="Resolve social media URLs into direct download links with metadata.",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    # 本服务用 X-API-Key 头鉴权，不依赖 cookie/HTTP Basic，无需带凭据。
    # 置 False 可让 allow_origins=["*"] 等通配符按规范正常生效（带凭据时会被弃用）。
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(resolve_router, prefix="/api", tags=["resolve"])
app.include_router(dashboard_router, prefix="/api", tags=["dashboard"])
app.include_router(stream_router, prefix="/api", tags=["stream"])

# Static files for dashboard
_static_dir = Path(__file__).parent / "static"
if _static_dir.exists():
    app.mount("/dashboard", StaticFiles(directory=str(_static_dir), html=True), name="dashboard")


@app.get("/")
async def root():
    """Root endpoint with service info."""
    return {
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "status": "running",
        "dashboard": "/dashboard/",
    }


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {
        "status": "ok",
        "version": settings.APP_VERSION,
        "git_sha": settings.GIT_SHA,
    }


@app.get("/health/translation")
async def translation_health():
    """翻译子系统健康状态，不作为容器存活探针。"""
    translation_service = get_translation_service()
    status = translation_service.health_status
    return {"status": status, "circuit_open": status == "unavailable"}


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler."""
    logger.opt(exception=exc).error("Unhandled exception: {}", exc)
    return JSONResponse(
        status_code=500,
        content={"success": False, "error": "Internal server error"},
    )
