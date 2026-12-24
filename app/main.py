"""CareLine API (FastAPI)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import Settings, get_settings
from app.core.logging import request_id_var, setup_logging
from app.core.runtime import Runtime
from app.modules.auth.internal_router import router as internal_router
from app.modules.conversations.router import router as customer_router
from app.modules.files.router import router as files_router
from app.modules.inbox.router import router as inbox_router
from app.modules.jobs.outbox import run_relay
from app.modules.knowledge.router import router as knowledge_router
from app.modules.realtime.router import router as realtime_router

logger = logging.getLogger("careline")


async def _periodic(rt: Runtime, stop: asyncio.Event) -> None:
    """In-process scheduler for development. Production uses Celery beat."""
    from app.modules.conversations.jobs import PERIODIC_JOBS
    from app.modules.jobs.registry import load_jobs

    jobs = load_jobs()
    last: dict[str, float] = {}
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        for name, every in PERIODIC_JOBS.items():
            if loop.time() - last.get(name, 0) >= every:
                last[name] = loop.time()
                try:
                    await jobs[name](rt)
                except Exception:  # noqa: BLE001
                    logger.exception("periodic job failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


def create_app(settings: Settings | None = None, runtime_factory=None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        rt = runtime_factory(settings) if runtime_factory else Runtime.create(settings)
        app.state.rt = rt
        stop = asyncio.Event()
        background = []
        if settings.run_outbox_relay_in_process:
            background.append(asyncio.create_task(run_relay(rt, stop)))
        if settings.job_backend == "inprocess" and settings.env != "test":
            background.append(asyncio.create_task(_periodic(rt, stop)))
        try:
            yield
        finally:
            stop.set()
            for task in background:
                try:
                    await asyncio.wait_for(task, timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    task.cancel()
            await rt.close()

    app = FastAPI(
        title="CareLine API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,  # bearer tokens only, no cookies
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID"],
        max_age=600,
    )

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        rid = request.headers.get(settings.request_id_header) or uuid.uuid4().hex
        token = request_id_var.set(rid[:64])
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers[settings.request_id_header] = rid[:64]
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        logger.exception("unhandled error", extra={"fields": {"path": request.url.path}})
        return JSONResponse(status_code=500, content={"detail": "Something went wrong", "request_id": request_id_var.get()})

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request):
        rt: Runtime = request.app.state.rt
        checks = {}
        try:
            async with rt.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            checks["database"] = "ok"
        except Exception:  # noqa: BLE001
            checks["database"] = "down"
        try:
            await rt.redis.ping()
            checks["redis"] = "ok"
        except Exception:  # noqa: BLE001
            checks["redis"] = "down"  # chat still works; clients fall back to polling
        status = 200 if checks["database"] == "ok" else 503
        return JSONResponse(status_code=status, content=checks)

    app.include_router(customer_router)
    app.include_router(files_router)
    app.include_router(realtime_router)
    app.include_router(inbox_router)
    app.include_router(knowledge_router)
    app.include_router(internal_router)
    return app


def get_app() -> FastAPI:
    """Uvicorn factory: `uvicorn app.main:get_app --factory`."""
    return create_app()
