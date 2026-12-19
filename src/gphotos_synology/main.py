"""FastAPI application factory, lifespan manager, security middleware, and CLI entrypoint."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from gphotos_synology import __version__
from gphotos_synology.config import ConfigManager, Settings
from gphotos_synology.database import StateDB
from gphotos_synology.profiles import ProfileRegistry
from gphotos_synology.updater import UpdateService
from gphotos_synology.web.routes import create_api_router
from gphotos_synology.web.security import SecurityMiddleware, load_or_create_api_token
from gphotos_synology.worker.pipeline import MigrationPipeline
from gphotos_synology.worker.scheduler import BackgroundScheduler

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
_req_logger = logging.getLogger("gphotos_synology.http")
SLOW_REQUEST_WARN_MS = 1000.0


@dataclass
class AppContext:
    registry: ProfileRegistry
    config_manager: ConfigManager
    db: StateDB
    pipeline: MigrationPipeline
    scheduler: BackgroundScheduler
    updater: UpdateService
    effective_api_token: str = ""


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )


def create_app(
    base_settings: Settings | None = None,
    *,
    start_worker: bool = True,
) -> FastAPI:
    """Create and wire the FastAPI app with multi-user ProfileRegistry, SQLite, and scheduler."""
    configure_logging()
    settings = base_settings or Settings()
    registry = ProfileRegistry(base_settings=settings)
    default_ctx = registry.get_context("default")
    scheduler = BackgroundScheduler(
        config_manager=default_ctx.config_manager,
        db=default_ctx.db,
        pipeline=default_ctx.pipeline,
        registry=registry,
    )
    updater = UpdateService()
    effective_api_token = load_or_create_api_token(default_ctx.config_manager.settings)
    ctx = AppContext(
        registry=registry,
        config_manager=default_ctx.config_manager,
        db=default_ctx.db,
        pipeline=default_ctx.pipeline,
        scheduler=scheduler,
        updater=updater,
        effective_api_token=effective_api_token,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_worker:
            ctx.scheduler.start()
        try:
            yield
        finally:
            if start_worker:
                ctx.scheduler.stop()

    fastapi_app = FastAPI(
        title="Google Photos -> Synology DSM Migrator",
        version=__version__,
        lifespan=lifespan,
    )
    fastapi_app.state.ctx = ctx

    @fastapi_app.middleware("http")
    async def request_timing_middleware(request: Request, call_next):
        path = request.url.path
        method = request.method
        t0 = time.monotonic()
        if path.startswith("/api/"):
            _req_logger.debug("HTTP start %s %s", method, path)
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            _req_logger.warning("HTTP error %s %s after %.1fms", method, path, elapsed_ms)
            raise
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        response.headers["X-Response-Time-Ms"] = f"{elapsed_ms:.1f}"
        if path.startswith("/api/"):
            if elapsed_ms >= SLOW_REQUEST_WARN_MS:
                _req_logger.warning(
                    "Slow HTTP %s %s -> %d in %.1fms",
                    method,
                    path,
                    response.status_code,
                    elapsed_ms,
                )
            else:
                _req_logger.debug(
                    "HTTP done %s %s -> %d in %.1fms",
                    method,
                    path,
                    response.status_code,
                    elapsed_ms,
                )
        return response

    fastapi_app.add_middleware(SecurityMiddleware)
    fastapi_app.include_router(create_api_router())

    if STATIC_DIR.is_dir():
        fastapi_app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @fastapi_app.get("/", include_in_schema=False)
        def serve_dashboard() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return fastapi_app


def cli() -> None:
    settings = Settings()
    uvicorn.run(
        create_app(base_settings=settings),
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )


if __name__ == "__main__":
    cli()
