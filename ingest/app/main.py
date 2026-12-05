from __future__ import annotations

import asyncio
import math
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import models
from .config import Settings, get_settings
from .db import Base, engine, get_db
from .limits import BodySizeLimitMiddleware
from .observability import (
    RequestContextMiddleware,
    configure_logging,
    get_logger,
    init_error_tracking,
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
    settings = get_settings()
    configure_logging(level=settings.log_level, log_format=settings.log_format)
    init_error_tracking(
        sentry_dsn=settings.sentry_dsn,
        environment=settings.environment,
        traces_sample_rate=settings.sentry_traces_sample_rate,
    )
    logger = get_logger("main")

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
    async def readyz(
        db: AsyncSession = Depends(get_db),
        cfg: Settings = Depends(get_settings),
    ) -> JSONResponse:
        """Readiness probe verifying Postgres connectivity (unlike `/healthz`)."""
        try:
            await asyncio.wait_for(
                db.execute(text("SELECT 1")),
                timeout=cfg.readyz_timeout_seconds,
            )
        except Exception as exc:
            try:
                await db.rollback()
            except Exception:
                pass
            logger.warning(
                "Readiness check failed: database unreachable",
                extra={
                    "event": "readyz.db_error",
                    "error_type": type(exc).__name__,
                },
            )
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "database": "error"},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "database": "ok"},
        )

    return app


app = create_app()
