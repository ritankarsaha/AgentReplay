from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from . import models
from .config import get_settings
from .db import Base, engine
from .limits import BodySizeLimitMiddleware
from .observability import install_observability
from .routers import account, activity, auth_events, evidence, govern, regression, runs, spans, usage


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.environment == "development":
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="AgentReplay Ingest API", version="0.1.0", lifespan=lifespan)

    settings = get_settings()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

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
        """Liveness only: confirms that the API process is running."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["meta"])
    async def readyz() -> JSONResponse:
        """Readiness for traffic routing: require both PostgreSQL and Redis."""
        checks = {"database": "ok", "broker": "ok"}
        try:
            async with asyncio.timeout(2):
                async with engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
        except Exception:
            checks["database"] = "unavailable"

        try:
            import redis

            client = redis.Redis.from_url(
                get_settings().redis_url,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
            )
            broker_ok = await asyncio.wait_for(asyncio.to_thread(client.ping), timeout=1)
            client.close()
            if not broker_ok:
                checks["broker"] = "unavailable"
        except Exception:
            checks["broker"] = "unavailable"

        ready = all(value == "ok" for value in checks.values())
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready", "checks": checks},
        )

    install_observability(app)
    return app


app = create_app()
