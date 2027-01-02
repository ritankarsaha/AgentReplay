from __future__ import annotations

import math
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import models  
from .config import get_settings
from .db import Base, engine, get_db
from .limits import BodySizeLimitMiddleware
from .observability import (
    RequestContextMiddleware,
    configure_logging,
    metrics,
    probe_redis_broker,
)
from .routers import account, activity, auth_events, evidence, govern, regression, runs, spans, usage


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.environment == "development":

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    yield


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(title="AgentReplay Ingest API", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Python's json.loads accepts NaN/Infinity by default; Starlette's
        # JSONResponse rejects non-finite floats when rendering error["input"].
        detail = jsonable_encoder(
            exc.errors(),
            custom_encoder={float: lambda v: v if math.isfinite(v) else str(v)},
        )
        return JSONResponse(status_code=422, content={"detail": detail})

    settings = get_settings()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware)

    app.include_router(account.router)
    app.include_router(spans.router)
    app.include_router(runs.router)
    app.include_router(activity.router)
    app.include_router(regression.router)
    app.include_router(auth_events.router)
    app.include_router(usage.router)
    app.include_router(govern.router)
    app.include_router(evidence.router)

    @app.get("/healthz", tags=["meta"])
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", tags=["meta"])
    async def readyz(db: AsyncSession = Depends(get_db)) -> JSONResponse:
        checks: dict[str, str] = {}
        try:
            await db.execute(text("SELECT 1"))
            checks["database"] = "ok"
        except Exception:
            checks["database"] = "error"

        broker_ok, queue_depth = probe_redis_broker(get_settings().redis_url)
        if broker_ok:
            checks["broker"] = "ok"
            if queue_depth is not None:
                metrics.celery_queue_depth.set(queue_depth, queue="celery")
        else:
            checks["broker"] = "error"

        ready = all(status == "ok" for status in checks.values())
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready", "checks": checks},
        )

    @app.get("/metrics", tags=["meta"], response_class=PlainTextResponse)
    async def prometheus_metrics() -> PlainTextResponse:
        return PlainTextResponse(
            content=metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    return app


app = create_app()
