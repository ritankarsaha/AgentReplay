from __future__ import annotations

import logging
import math
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import models
from .config import get_settings
from .db import Base, engine
from .errors import (
    REQUEST_ID_CTX,
    DatabaseUnavailableError,
    get_request_id,
    internal_error_response,
    is_db_unavailable_error,
    resolve_request_id,
    sanitize_log_value,
    service_unavailable_response,
)
from .limits import BodySizeLimitMiddleware
from .routers import account, activity, auth_events, evidence, govern, regression, runs, spans, usage

logger = logging.getLogger("agentreplay.ingest")


class RequestIdMiddleware:
    """Attach a per-request correlation ID and act as an unhandled-error boundary.

    Runs inside `CORSMiddleware` so even fallback 503/500 responses preserve
    CORS headers and never leak raw tracebacks or plain-text 500s to clients.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_rid = None
        for key, value in scope.get("headers", ()):
            if key == b"x-request-id":
                raw_rid = value.decode("latin-1")
                break

        request_id = resolve_request_id(raw_rid)
        scope.setdefault("state", {})["request_id"] = request_id
        ctx_token = REQUEST_ID_CTX.set(request_id)
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                if "x-request-id" not in headers:
                    headers["x-request-id"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            method = sanitize_log_value(str(scope.get("method", "?")))
            path = sanitize_log_value(str(scope.get("path", "?")))
            if is_db_unavailable_error(exc):
                logger.exception(
                    "Database unavailable (request_id=%s, method=%s, path=%s)",
                    request_id,
                    method,
                    path,
                    extra={"request_id": request_id},
                )
                if not response_started:
                    response = service_unavailable_response(request_id)
                    await response(scope, receive, send)
                return

            logger.exception(
                "Unhandled exception (request_id=%s, method=%s, path=%s)",
                request_id,
                method,
                path,
                extra={"request_id": request_id},
            )
            if not response_started:
                response = internal_error_response(request_id)
                await response(scope, receive, send)
        finally:
            REQUEST_ID_CTX.reset(ctx_token)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if settings.environment == "development":

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    yield


def create_app() -> FastAPI:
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

    @app.exception_handler(DatabaseUnavailableError)
    async def database_unavailable_handler(
        request: Request, exc: DatabaseUnavailableError
    ) -> JSONResponse:
        rid = get_request_id(request)
        return service_unavailable_response(
            rid, detail=exc.detail, retry_after=exc.retry_after
        )

    @app.exception_handler(SQLAlchemyError)
    async def sqlalchemy_exception_handler(
        request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        rid = get_request_id(request)
        logger.exception(
            "Database error (request_id=%s, method=%s, path=%s)",
            rid,
            sanitize_log_value(request.method),
            sanitize_log_value(request.url.path),
            extra={"request_id": rid},
        )
        if is_db_unavailable_error(exc):
            return service_unavailable_response(rid)
        return internal_error_response(rid)

    settings = get_settings()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(RequestIdMiddleware)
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
        return {"status": "ok"}

    return app


app = create_app()
