"""Error types, DB-failure classification, and per-request correlation IDs.

Auth lookups (`app/deps.py`) and request handlers must never leak raw tracebacks
or turn database outages / schema drift into bare HTTP 500s. Keeping these
helpers in one small module avoids circular imports between `main`, `db`, and
`deps`.
"""
from __future__ import annotations

import re
import socket
import uuid
from contextvars import ContextVar
from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    DisconnectionError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
    SQLAlchemyError,
    TimeoutError as SATimeoutError,
)

DEFAULT_RETRY_AFTER_SECONDS = 5
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

REQUEST_ID_CTX: ContextVar[Optional[str]] = ContextVar("request_id", default=None)


def resolve_request_id(raw: Optional[str]) -> str:
    """Return a validated caller-supplied request ID or generate a fresh one."""
    if raw:
        candidate = raw.strip()
        if _SAFE_REQUEST_ID_RE.match(candidate):
            return candidate
    return uuid.uuid4().hex


def get_request_id(request: Optional[Request] = None) -> str:
    """Return the active request ID from request state, contextvar, or a fallback UUID."""
    if request is not None:
        rid = getattr(request.state, "request_id", None)
        if rid:
            return str(rid)
    rid = REQUEST_ID_CTX.get()
    if rid:
        return rid
    return uuid.uuid4().hex


class DatabaseUnavailableError(Exception):
    """Raised when a required DB operation fails due to outage or schema drift."""

    def __init__(
        self,
        detail: str = "Database temporarily unavailable",
        *,
        retry_after: int = DEFAULT_RETRY_AFTER_SECONDS,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after = max(1, int(retry_after))


_PG_SCHEMA_DRIFT_ERRORS = frozenset(
    {
        "UndefinedColumnError",
        "UndefinedTableError",
        "InvalidSchemaNameError",
        "InsufficientPrivilegeError",
    }
)

_PG_OUTAGE_ERRORS = frozenset(
    {
        "CannotConnectNowError",
        "AdminShutdownError",
        "CrashShutdownError",
        "TooManyConnectionsError",
        "ConnectionFailureError",
        "ConnectionDoesNotExistError",
        "InvalidCatalogNameError",
        "PostgresConnectionError",
        "InterfaceError",
    }
)


def sanitize_log_value(value: str) -> str:
    """Strip control/newline characters before logging untrusted request metadata."""
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in value)


def _is_driver_db_error(exc: BaseException) -> bool:
    module = type(exc).__module__ or ""
    return module.startswith("asyncpg") or module.startswith("sqlite3")


def is_db_unavailable_error(exc: BaseException) -> bool:
    """True for DB connectivity/outage or schema-drift errors that warrant HTTP 503."""
    if isinstance(exc, DatabaseUnavailableError):
        return True
    if isinstance(
        exc,
        (
            OperationalError,
            InterfaceError,
            DisconnectionError,
            SATimeoutError,
            ConnectionError,
            TimeoutError,
            socket.gaierror,
            socket.herror,
        ),
    ):
        return True
    if isinstance(exc, ProgrammingError):
        # Postgres reports missing columns/tables from unapplied migrations as ProgrammingError.
        orig = getattr(exc, "orig", None)
        orig_name = type(orig).__name__ if orig is not None else ""
        if orig_name in _PG_SCHEMA_DRIFT_ERRORS:
            return True
    if isinstance(exc, DBAPIError) and not isinstance(exc, (IntegrityError, DataError, ProgrammingError)):
        if getattr(exc, "connection_invalidated", False):
            return True
        orig = getattr(exc, "orig", None)
        if orig is not None:
            if isinstance(orig, (ConnectionError, TimeoutError, socket.gaierror, socket.herror)):
                return True
            if type(orig).__name__ in _PG_OUTAGE_ERRORS:
                return True
    return _is_driver_db_error(exc)


def is_auth_db_error(exc: BaseException) -> bool:
    """True for any DB failure during read-only auth lookup (outage or schema mismatch)."""
    return isinstance(exc, (SQLAlchemyError, OSError)) or is_db_unavailable_error(exc)


def service_unavailable_response(
    request_id: str,
    *,
    detail: str = "Database temporarily unavailable",
    retry_after: int = DEFAULT_RETRY_AFTER_SECONDS,
) -> JSONResponse:
    """Build a stable 503 JSON response with `Retry-After` and `X-Request-ID`."""
    return JSONResponse(
        status_code=503,
        content={
            "detail": detail,
            "error": "database_unavailable",
            "request_id": request_id,
        },
        headers={
            "Retry-After": str(max(1, int(retry_after))),
            "X-Request-ID": request_id,
        },
    )


def internal_error_response(request_id: str) -> JSONResponse:
    """Build a safe 500 JSON response that never leaks exception details."""
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal server error",
            "error": "internal_server_error",
            "request_id": request_id,
        },
        headers={"X-Request-ID": request_id},
    )
