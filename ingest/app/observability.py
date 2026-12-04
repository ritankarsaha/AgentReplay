"""Request context + structured, payload-free logging for the ingest service.

Contract: docs/observability.md. Everything here exists to make one guarantee
hold *by construction*: a customer payload (prompt, response, tool I/O) cannot
reach a log line.

How that is enforced, in order of importance:

1. **Allowlist of output fields.** A record is rendered from a fixed set of
   keys; unknown `extra=` keys are dropped, not passed through.
2. **No argument interpolation for our own loggers.** `logger.info("evt %s", x)`
   renders as the literal template `evt %s`. Events are static names; data goes
   in allowlisted `extra` fields. (Only the `uvicorn` lifecycle loggers, which we
   don't author, are interpolated so startup lines stay readable.)
3. **No tracebacks or exception messages.** Only the exception *class name*
   (`error_type`) and `file:line:function` frames (`error_location`).
4. **Values are coerced** to primitives, control-character stripped and
   truncated; arbitrary objects are reduced to their type name, never `repr`'d.

Metrics are added to this module in a later phase.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
import time
import traceback
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "x-request-id"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# Keys that may be bound to the ambient request/task context via `bind()` /
# `log_context()`, and are then stamped on every record emitted within it.
BINDABLE_FIELDS = frozenset({"request_id", "project_id", "run_id", "task"})
# Keys a caller may pass via `extra=`.
EXTRA_FIELDS = BINDABLE_FIELDS | frozenset(
    {"method", "route", "status", "duration_ms", "error_type", "error_location"}
)
# Output order; `ts, level, logger, msg` are always present.
LOG_FIELDS = (
    "ts", "level", "logger", "msg", "request_id", "method", "route", "status",
    "duration_ms", "project_id", "run_id", "task", "error_type", "error_location",
)
assert set(LOG_FIELDS) == EXTRA_FIELDS | {"ts", "level", "logger", "msg"}

MAX_MSG_CHARS = 300
MAX_VALUE_CHARS = 200
MAX_TRACE_FRAMES = 8

# Loggers whose messages we don't author and whose lifecycle lines are safe to
# interpolate. Everything else is rendered from the literal template only.
_INTERPOLATED_LOGGER_ROOTS = frozenset({"uvicorn"})

# Probe/scrape routes: logged at DEBUG so a 30s health check doesn't drown real traffic.
QUIET_ROUTES = frozenset({"/healthz", "/readyz", "/metrics"})

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")

logger = logging.getLogger("agentreplay.ingest")


# --- ambient context ---------------------------------------------------------
# The context value is a *mutable dict* so a field bound deep in the stack (e.g.
# `project_id` once auth resolves it) is visible to the middleware's access log
# even though the contextvar itself may have been copied (threadpool, tasks).
_ctx: ContextVar[Optional[Dict[str, Any]]] = ContextVar("agentreplay_log_ctx", default=None)


def bind(**fields: Any) -> None:
    """Attach allowlisted fields (`project_id`, `run_id`, ...) to the current context.

    A no-op outside a request/task context, and silently ignores non-allowlisted keys.
    """
    ctx = _ctx.get()
    if ctx is None:
        return
    for key, value in fields.items():
        if key in BINDABLE_FIELDS and value is not None:
            ctx[key] = value


def current_request_id() -> Optional[str]:
    ctx = _ctx.get()
    return ctx.get("request_id") if ctx else None


@contextlib.contextmanager
def log_context(**fields: Any) -> Iterator[Dict[str, Any]]:
    """Open a fresh logging context (used by Celery tasks; requests use the middleware)."""
    ctx = {k: v for k, v in fields.items() if k in BINDABLE_FIELDS and v is not None}
    token = _ctx.set(ctx)
    try:
        yield ctx
    finally:
        _ctx.reset(token)


# --- sanitising --------------------------------------------------------------
def _clean(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    # Never `str()`/`repr()` an arbitrary object: that is where payloads leak.
    text = value if isinstance(value, str) else type(value).__name__
    return _CONTROL_CHARS.sub(" ", text)[:MAX_VALUE_CHARS]


def error_location(exc: BaseException, max_frames: int = MAX_TRACE_FRAMES) -> str:
    """`file:line:function` frames, innermost first. No source text, no message, no locals."""
    frames = traceback.extract_tb(exc.__traceback__)[-max_frames:]
    return " <- ".join(
        f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in reversed(frames)
    )


def _record_fields(record: logging.LogRecord) -> Dict[str, Any]:
    """Project a LogRecord onto the allowlist. The single sanitising code path."""
    template = record.msg if isinstance(record.msg, str) else type(record.msg).__name__
    message = template
    if record.name.split(".", 1)[0] in _INTERPOLATED_LOGGER_ROOTS:
        try:
            message = record.getMessage()
        except Exception:  # malformed %-format from a third party must not break logging
            message = template

    fields: Dict[str, Any] = {
        "ts": datetime.fromtimestamp(record.created, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "level": record.levelname,
        "logger": record.name,
        "msg": _CONTROL_CHARS.sub(" ", message)[:MAX_MSG_CHARS],
    }

    ctx = _ctx.get() or {}
    for key in BINDABLE_FIELDS:
        if key in ctx:
            fields[key] = _clean(ctx[key])
    for key in EXTRA_FIELDS:
        value = record.__dict__.get(key)
        if value is not None:
            fields[key] = _clean(value)

    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        fields.setdefault("error_type", type(exc).__name__)
        fields.setdefault("error_location", error_location(exc))
    return {k: fields[k] for k in LOG_FIELDS if fields.get(k) is not None}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, allowlisted fields only."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(_record_fields(record), separators=(",", ":"), ensure_ascii=True)


class TextFormatter(logging.Formatter):
    """Human-readable local-dev rendering of the *same* allowlisted fields."""

    def format(self, record: logging.LogRecord) -> str:
        fields = _record_fields(record)
        head = f"{fields.pop('ts')} {fields.pop('level'):<7} {fields.pop('logger')} {fields.pop('msg')}"
        tail = " ".join(f"{k}={v}" for k, v in fields.items())
        return f"{head} {tail}".rstrip()


_HANDLER_MARK = "_agentreplay_handler"


def configure_logging(log_format: str = "json", log_level: str = "INFO") -> None:
    """Install our handler on the root logger. Idempotent; safe to call repeatedly."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    setattr(handler, _HANDLER_MARK, True)
    root.addHandler(handler)
    root.setLevel(log_level)

    # Route uvicorn through the root handler (one format, one sanitiser). Its access
    # log is replaced by RequestContextMiddleware's, which logs the route template
    # and never the query string.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True


# --- request middleware ------------------------------------------------------
def _request_id_from(scope: Scope) -> str:
    for name, value in scope.get("headers", ()):
        if name == b"x-request-id":
            candidate = value.decode("latin-1")
            if _REQUEST_ID_RE.match(candidate):
                return candidate
            break  # present but malformed: replace, never echo
    return uuid.uuid4().hex


class RequestContextMiddleware:
    """Outermost middleware: request id, access log, and the last-resort 500.

    - Accepts a well-formed inbound `X-Request-ID`, otherwise generates one, and
      echoes it on *every* response (including 413/429/500 produced elsewhere).
    - Emits one access-log record per request: method, route *template*, status,
      duration. Never bodies, headers or query strings.
    - Converts an unhandled exception into a JSON 500 carrying the request id,
      logging only the class name and `file:line:function` frames.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id_from(scope)
        token = _ctx.set({"request_id": request_id})
        started_at = time.perf_counter()
        status: Optional[int] = None
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                status = message["status"]
                response_started = True
                message.setdefault("headers", [])
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_id)
            except Exception as exc:
                logger.error(
                    "unhandled_exception",
                    extra={"error_type": type(exc).__name__, "error_location": error_location(exc)},
                )
                if response_started:
                    raise  # headers already sent; let the server drop the connection
                await JSONResponse(
                    {"detail": "Internal server error", "request_id": request_id}, status_code=500
                )(scope, receive, send_with_id)
        finally:
            self._access_log(scope, status, time.perf_counter() - started_at)
            _ctx.reset(token)

    @staticmethod
    def _access_log(scope: Scope, status: Optional[int], elapsed_s: float) -> None:
        route = getattr(scope.get("route"), "path", None) or "unmatched"
        if route in QUIET_ROUTES and (status is None or status < 500):
            level = logging.DEBUG
        elif status is not None and status >= 500:
            level = logging.ERROR
        elif status is not None and status >= 400:
            level = logging.WARNING
        else:
            level = logging.INFO
        logger.log(
            level,
            "request",
            extra={
                "method": scope.get("method"),
                "route": route,
                "status": status,
                "duration_ms": round(elapsed_s * 1000.0, 2),
            },
        )
