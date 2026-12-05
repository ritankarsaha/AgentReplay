"""Regression tests for auth-path error handling, DB outages, schema drift, and request IDs (issue #101)."""
from __future__ import annotations

import logging
import socket

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

import app.crud as crud
from app.db import get_db, make_session_factory
from app.main import app

from .conftest import OWNER_EMAIL, TEST_PROJECT_ID, auth_headers, viewer_headers


class _UndefinedColumnError(Exception):
    """Test double matching asyncpg's UndefinedColumnError class name."""


_UndefinedColumnError.__name__ = "UndefinedColumnError"


def _override_db_with_error(exc_factory, *, fail_on_enter: bool = False):
    """Temporarily replace `get_db` with a failing session or connection."""

    class _FailingSession:
        async def scalar(self, *_args, **_kwargs):
            raise exc_factory()

        async def execute(self, *_args, **_kwargs):
            raise exc_factory()

        async def scalars(self, *_args, **_kwargs):
            raise exc_factory()

        async def commit(self):
            raise exc_factory()

        async def rollback(self):
            raise exc_factory()

    async def _broken_get_db():
        if fail_on_enter:
            raise exc_factory()
        yield _FailingSession()

    return _broken_get_db


def _assert_503_unavailable(resp: httpx.Response, *, expected_rid: str | None = None) -> str:
    assert resp.status_code == 503
    assert "retry-after" in resp.headers
    assert int(resp.headers["retry-after"]) >= 1
    assert "x-request-id" in resp.headers
    body = resp.json()
    assert body["error"] == "database_unavailable"
    assert body["detail"] == "Database temporarily unavailable"
    assert body["request_id"] == resp.headers["x-request-id"]
    if expected_rid is not None:
        assert body["request_id"] == expected_rid
    return body["request_id"]


# --- bad key & missing / malformed headers (healthy DB) ---------------------


async def test_unknown_api_key_returns_401(client):
    resp = await client.get("/v1/runs", headers=auth_headers("ar_unknown_key_12345"))
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid API key"
    assert resp.headers.get("x-request-id")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer    "},
        {"Authorization": "Bearer key with spaces"},
        {"Authorization": "Bearer bad\tkey"},
    ],
)
async def test_missing_or_malformed_auth_header_returns_401(client, headers):
    resp = await client.get("/v1/runs", headers=headers)
    assert resp.status_code == 401
    assert resp.headers.get("x-request-id")


# --- DB down / unreachable --------------------------------------------------


async def test_db_down_returns_503_with_retry_after_and_logs_request_id(client, caplog):
    previous = app.dependency_overrides[get_db]
    caller_key = "ar_test_caller_key_12345"
    app.dependency_overrides[get_db] = _override_db_with_error(
        lambda: OperationalError("SELECT 1", {}, Exception("connection refused"))
    )
    try:
        with caplog.at_level(logging.ERROR, logger="agentreplay.ingest"):
            resp = await client.get(
                "/v1/runs",
                headers={**auth_headers(caller_key), "X-Request-ID": "req-db-down-1"},
            )
    finally:
        app.dependency_overrides[get_db] = previous

    rid = _assert_503_unavailable(resp, expected_rid="req-db-down-1")
    assert any(rid in rec.getMessage() for rec in caplog.records)
    assert all(caller_key not in rec.getMessage() for rec in caplog.records)


async def test_db_connect_failure_returns_503_and_missing_header_still_401(client):
    previous = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = _override_db_with_error(
        lambda: OperationalError("CONNECT", {}, Exception("database paused")),
        fail_on_enter=True,
    )
    try:
        missing = await client.get("/v1/runs")
        assert missing.status_code == 401

        malformed = await client.get("/v1/runs", headers={"Authorization": "Bearer bad token"})
        assert malformed.status_code == 401

        with_key = await client.get("/v1/runs", headers=auth_headers("ar_valid_shape_key"))
        _assert_503_unavailable(with_key)
    finally:
        app.dependency_overrides[get_db] = previous


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: ConnectionRefusedError("postgres refused"),
        lambda: TimeoutError("db connect timed out"),
        lambda: socket.gaierror("db host dns lookup failed"),
        lambda: DBAPIError("SELECT 1", {}, Exception("connection dropped"), connection_invalidated=True),
    ],
)
async def test_auth_connection_and_timeout_errors_return_503(client, exc_factory):
    previous = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = _override_db_with_error(exc_factory)
    try:
        resp = await client.get("/v1/runs", headers=auth_headers("ar_some_key"))
    finally:
        app.dependency_overrides[get_db] = previous

    _assert_503_unavailable(resp)


async def test_viewer_auth_db_down_returns_503(client):
    previous = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = _override_db_with_error(
        lambda: OperationalError("SELECT projects", {}, Exception("db down"))
    )
    try:
        resp = await client.get(
            "/v1/runs",
            headers=viewer_headers(email=OWNER_EMAIL, project_id=TEST_PROJECT_ID),
        )
    finally:
        app.dependency_overrides[get_db] = previous

    _assert_503_unavailable(resp)


async def test_non_auth_db_failure_returns_503(client, monkeypatch):
    async def broken_list_runs(*_args, **_kwargs):
        raise OperationalError("SELECT runs", {}, Exception("connection lost"))

    monkeypatch.setattr(crud, "list_runs", broken_list_runs)
    resp = await client.get("/v1/runs", headers=auth_headers())
    _assert_503_unavailable(resp)


async def test_integrity_error_is_not_misclassified_as_503(client, monkeypatch):
    async def broken_list_runs(*_args, **_kwargs):
        raise IntegrityError("INSERT", {}, Exception("unique violation"))

    monkeypatch.setattr(crud, "list_runs", broken_list_runs)
    resp = await client.get(
        "/v1/runs",
        headers={**auth_headers(), "X-Request-ID": "req-integrity-1"},
    )
    assert resp.status_code == 500
    assert resp.headers.get("x-request-id") == "req-integrity-1"
    assert resp.json()["error"] == "internal_server_error"
    assert "retry-after" not in resp.headers


async def test_get_db_rollback_failure_does_not_mask_503(monkeypatch):
    """Real `get_db()` must preserve 503 even if session.rollback() also fails."""

    class _DeadSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def scalar(self, *_args, **_kwargs):
            raise OperationalError("SELECT projects", {}, Exception("db gone"))

        async def commit(self):
            raise OperationalError("COMMIT", {}, Exception("db gone"))

        async def rollback(self):
            raise OperationalError("ROLLBACK", {}, Exception("socket closed"))

    import app.db as db_mod

    monkeypatch.setattr(db_mod, "SessionLocal", lambda: _DeadSession())
    saved_override = app.dependency_overrides.pop(get_db, None)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/v1/runs", headers=auth_headers("ar_some_key"))
    finally:
        if saved_override is not None:
            app.dependency_overrides[get_db] = saved_override

    _assert_503_unavailable(resp)


# --- Schema mismatch (one migration behind 0006) ----------------------------


async def test_schema_mismatch_pre_0006_returns_503_never_500(client, caplog):
    """Reproduce migration 0006 unapplied: `projects` has `api_key`, not `api_key_hash`."""
    legacy_engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with legacy_engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE projects ("
                "id VARCHAR NOT NULL PRIMARY KEY, "
                "name VARCHAR NOT NULL, "
                "api_key VARCHAR NOT NULL, "
                "created_at DATETIME DEFAULT CURRENT_TIMESTAMP"
                ")"
            )
        )

    legacy_factory = make_session_factory(legacy_engine)

    async def _legacy_get_db():
        async with legacy_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    previous = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = _legacy_get_db
    try:
        with caplog.at_level(logging.ERROR, logger="agentreplay.ingest"):
            bad_key_resp = await client.get(
                "/v1/runs",
                headers={**auth_headers("not-a-real-key"), "X-Request-ID": "req-schema-1"},
            )
            viewer_resp = await client.get(
                "/v1/runs",
                headers=viewer_headers(email=OWNER_EMAIL, project_id=TEST_PROJECT_ID),
            )
            missing_hdr_resp = await client.get("/v1/runs")
            health_resp = await client.get("/healthz")
    finally:
        app.dependency_overrides[get_db] = previous
        await legacy_engine.dispose()

    rid = _assert_503_unavailable(bad_key_resp, expected_rid="req-schema-1")
    assert any(rid in rec.getMessage() for rec in caplog.records)
    _assert_503_unavailable(viewer_resp)
    assert missing_hdr_resp.status_code == 401
    assert health_resp.status_code == 200


async def test_postgres_undefined_column_programming_error_returns_503(client):
    previous = app.dependency_overrides[get_db]
    app.dependency_overrides[get_db] = _override_db_with_error(
        lambda: ProgrammingError(
            "SELECT projects.api_key_hash",
            {},
            _UndefinedColumnError("column projects.api_key_hash does not exist"),
        )
    )
    try:
        resp = await client.get("/v1/runs", headers=auth_headers("not-a-real-key"))
    finally:
        app.dependency_overrides[get_db] = previous

    _assert_503_unavailable(resp)


# --- Unhandled exceptions & request ID sanitization -------------------------


async def test_unhandled_exception_does_not_leak_and_logs_request_id(client, monkeypatch, caplog):
    async def explode(*_args, **_kwargs):
        raise RuntimeError("sensitive internal traceback detail")

    monkeypatch.setattr(crud, "list_runs", explode)
    with caplog.at_level(logging.ERROR, logger="agentreplay.ingest"):
        resp = await client.get(
            "/v1/runs",
            headers={**auth_headers(), "X-Request-ID": "req-boom-99"},
        )

    assert resp.status_code == 500
    assert resp.headers.get("x-request-id") == "req-boom-99"
    body = resp.json()
    assert body == {
        "detail": "Internal server error",
        "error": "internal_server_error",
        "request_id": "req-boom-99",
    }
    assert "sensitive internal traceback detail" not in resp.text
    assert any("req-boom-99" in rec.getMessage() for rec in caplog.records)


async def test_unsafe_request_id_is_replaced(client):
    resp = await client.get(
        "/healthz",
        headers={"X-Request-ID": "bad id with spaces"},
    )
    assert resp.status_code == 200
    rid = resp.headers.get("x-request-id")
    assert rid
    assert rid != "bad id with spaces"
