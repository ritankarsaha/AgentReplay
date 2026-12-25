"""Structured logging, request-id correlation, and optional error tracking.

Logs are single-line JSON records on stdout so log shippers (Fly.io, Datadog,
etc.) can index by `request_id` and `event` without parsing multi-line text.
Span payloads, request bodies, query strings, and auth headers/emails are
never logged or forwarded to error trackers.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LOGGER_NAME = "agentreplay_ingest"

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00-\x1f\x7f]")
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "x-viewer-email"})

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_sentry_enabled: bool = False


def get_logger(name: str = LOGGER_NAME) -> logging.Logger:
    """Return a child logger under the configured `agentreplay_ingest` hierarchy."""
    full_name = name if (name == LOGGER_NAME or name.startswith(f"{LOGGER_NAME}.")) else f"{LOGGER_NAME}.{name}"
    logger = logging.getLogger(full_name)
    if not any(isinstance(f, RequestIdLogFilter) for f in logger.filters):
        logger.addFilter(RequestIdLogFilter())
    return logger


def get_request_id() -> str:
    """Return the active HTTP request's correlation id, or '-' outside a request."""
    return _request_id_var.get()


def sanitize_log_value(value: str, *, max_len: int = 256) -> str:
    """Strip control/newline characters so untrusted values stay single-line."""
    cleaned = _CONTROL_CHARS_RE.sub("", value)
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def resolve_request_id(raw_header: Optional[str]) -> str:
    """Validate an incoming `X-Request-Id` or generate a fresh UUID4."""
    if raw_header:
        candidate = raw_header.strip()
        if _REQUEST_ID_RE.fullmatch(candidate):
            return candidate
    return str(uuid.uuid4())


_EXTRA_LOG_FIELDS = (
    "event",
    "method",
    "path",
    "status_code",
    "duration_ms",
    "run_id",
    "error_type",
    "stack",
)


class RequestIdLogFilter(logging.Filter):
    """Attach the active `request_id` to every `LogRecord` at emit time."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id()
        return True


class JsonLogFormatter(logging.Formatter):
    """Format log records as single-line JSON with `request_id` correlation."""

    def format(self, record: logging.LogRecord) -> str:
        req_id = getattr(record, "request_id", None) or get_request_id()
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": sanitize_log_value(record.getMessage(), max_len=1024),
            "request_id": req_id,
        }
        for field in _EXTRA_LOG_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                if isinstance(value, str):
                    max_len = 4096 if field == "stack" else 256
                    payload[field] = value if field == "stack" else sanitize_log_value(value, max_len=max_len)
                else:
                    payload[field] = value
        # Intentionally omit record.exc_info / str(exc) so DB errors never leak
        # SQL parameters (which can contain span payloads or user emails); call
        # sites pass `error_type` and `format_safe_traceback(exc)` instead.
        return json.dumps(payload, default=str, ensure_ascii=True)


def format_safe_traceback(exc: BaseException) -> str:
    """Format stack frames without the exception message/value (no SQL params/PII)."""
    return "".join(traceback.format_tb(exc.__traceback__))


def configure_logging(*, level: str = "INFO", log_format: str = "json") -> logging.Logger:
    """Configure the `agentreplay_ingest` logger idempotently."""
    logger = logging.getLogger(LOGGER_NAME)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)

    if not any(isinstance(f, RequestIdLogFilter) for f in logger.filters):
        logger.addFilter(RequestIdLogFilter())

    handler: Optional[logging.Handler] = next(
        (h for h in logger.handlers if getattr(h, "_agentreplay_handler", False)),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler(sys.stdout)
        setattr(handler, "_agentreplay_handler", True)
        logger.addHandler(handler)

    if log_format.lower() == "text":
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
    else:
        handler.setFormatter(JsonLogFormatter())

    return logger


def _scrub_sentry_event(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Strip request bodies, query strings, cookies, and auth headers before upload."""
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("data", None)
        request.pop("query_string", None)
        request.pop("cookies", None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                k: ("[Filtered]" if k.lower() in _SENSITIVE_HEADERS else v)
                for k, v in headers.items()
            }
    event.pop("user", None)
    tags = event.setdefault("tags", {})
    if isinstance(tags, dict):
        tags.setdefault("request_id", get_request_id())
    return event


def init_error_tracking(
    *,
    sentry_dsn: Optional[str],
    environment: str,
    traces_sample_rate: float = 0.0,
) -> bool:
    """Initialize optional Sentry error tracking with PII scrubbing enabled."""
    global _sentry_enabled
    if not sentry_dsn:
        _sentry_enabled = False
        return False

    logger = get_logger("observability")
    try:
        import sentry_sdk
    except ImportError:
        _sentry_enabled = False
        logger.warning(
            "Sentry DSN configured but sentry-sdk is not installed",
            extra={"event": "observability.sentry_not_installed"},
        )
        return False

    sentry_sdk.init(
        dsn=sentry_dsn,
        environment=environment,
        send_default_pii=False,
        traces_sample_rate=traces_sample_rate,
        before_send=_scrub_sentry_event,
    )
    _sentry_enabled = True
    logger.info(
        "Error tracking initialized",
        extra={"event": "observability.sentry_enabled"},
    )
    return True


def capture_exception(exc: BaseException) -> None:
    """Forward an exception to Sentry when enabled, without breaking callers."""
    if not _sentry_enabled:
        return
    try:
        import sentry_sdk

        with sentry_sdk.push_scope() as scope:
            scope.set_tag("request_id", get_request_id())
            sentry_sdk.capture_exception(exc)
    except Exception:
        # Error reporting must never mask the primary failure response.
        pass


class RequestContextMiddleware:
    """Pure ASGI middleware assigning `X-Request-Id` and emitting safe access logs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._logger = get_logger("http")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or ())
        raw_id = headers.get(b"x-request-id")
        incoming = raw_id.decode("latin-1") if raw_id is not None else None
        request_id = resolve_request_id(incoming)

        token = _request_id_var.set(request_id)
        start = time.perf_counter()
        status_code = 500
        response_started = False
        method = sanitize_log_value(str(scope.get("method", "")), max_len=16)
        path = sanitize_log_value(str(scope.get("path", "")), max_len=256)

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message["status"])
                raw_headers = list(message.get("headers") or [])
                filtered = [(k, v) for k, v in raw_headers if k.lower() != b"x-request-id"]
                filtered.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": filtered}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            status_code = 500
            self._logger.error(
                "Unhandled HTTP error",
                extra={
                    "event": "http.unhandled_exception",
                    "method": method,
                    "path": path,
                    "error_type": type(exc).__name__,
                    "stack": format_safe_traceback(exc),
                },
            )
            capture_exception(exc)
            if response_started:
                raise
            response = JSONResponse(
                status_code=500,
                content={"detail": "Internal server error", "request_id": request_id},
            )
            await response(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            self._logger.info(
                "HTTP request",
                extra={
                    "event": "http.request",
                    "method": method,
                    "path": path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )
            _request_id_var.reset(token)
