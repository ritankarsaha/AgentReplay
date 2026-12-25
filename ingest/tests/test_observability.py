from __future__ import annotations

import asyncio
import json
import logging
import sys
import types
import uuid

import httpx
import pytest

import app.observability as observability
from app.db import get_db
from app.main import app, create_app
from app.observability import (
    LOGGER_NAME,
    JsonLogFormatter,
    _scrub_sentry_event,
    configure_logging,
    init_error_tracking,
)

from .conftest import TEST_API_KEY, TEST_PROJECT_ID, auth_headers
from .test_spans import _span


async def test_readyz_returns_200_when_db_is_reachable(client):
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok"}
    assert "x-request-id" in resp.headers


async def test_readyz_returns_503_when_db_fails_without_leaking_details(client, caplog):
    class BrokenSession:
        async def execute(self, _stmt):
            raise RuntimeError("postgresql://user:supersecret@db.internal:5432/prod refused")

        async def rollback(self):
            return None

    async def _broken_db():
        yield BrokenSession()

    app.dependency_overrides[get_db] = _broken_db
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        resp = await client.get("/readyz")

    assert resp.status_code == 503
    assert resp.json() == {"status": "unavailable", "database": "error"}
    assert "supersecret" not in resp.text
    assert "db.internal" not in resp.text
    assert "supersecret" not in caplog.text
    assert "db.internal" not in caplog.text
    assert any(getattr(rec, "event", None) == "readyz.db_error" for rec in caplog.records)


async def test_readyz_returns_503_on_timeout(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_READYZ_TIMEOUT_SECONDS", "0.05")

    class SlowSession:
        async def execute(self, _stmt):
            await asyncio.sleep(0.5)

        async def rollback(self):
            return None

    async def _slow_db():
        yield SlowSession()

    app.dependency_overrides[get_db] = _slow_db
    resp = await client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json() == {"status": "unavailable", "database": "error"}


async def test_request_id_generated_propagated_and_validated(client):
    generated = await client.get("/healthz")
    req_id = generated.headers.get("x-request-id")
    assert req_id is not None
    uuid.UUID(req_id)

    propagated = await client.get("/healthz", headers={"X-Request-Id": "req-abc_123.45"})
    assert propagated.headers.get("x-request-id") == "req-abc_123.45"

    rejected = await client.get("/healthz", headers={"X-Request-Id": "invalid id with spaces"})
    replaced_id = rejected.headers.get("x-request-id")
    assert replaced_id is not None
    assert replaced_id != "invalid id with spaces"
    uuid.UUID(replaced_id)


async def test_structured_logs_include_request_id_and_omit_pii_and_span_payloads(client, caplog):
    formatter = JsonLogFormatter()
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        span = _span(run_id="run-log-safety")
        span["input"] = {"email": "alice@secret.example", "prompt": "SENSITIVE_SPAN_BODY"}
        span["output"] = {"answer": "SENSITIVE_OUTPUT_BODY"}
        resp = await client.post(
            "/v1/spans?secret_query=QUERY_SECRET_123",
            json={"project_id": TEST_PROJECT_ID, "spans": [span]},
            headers={**auth_headers(TEST_API_KEY), "X-Request-Id": "trace-log-check-1"},
        )

    assert resp.status_code == 202
    formatted_lines = [formatter.format(rec) for rec in caplog.records if rec.name.startswith(LOGGER_NAME)]
    parsed = [json.loads(line) for line in formatted_lines]

    http_logs = [entry for entry in parsed if entry.get("event") == "http.request"]
    assert len(http_logs) == 1
    entry = http_logs[0]
    assert entry["request_id"] == "trace-log-check-1"
    assert entry["method"] == "POST"
    assert entry["path"] == "/v1/spans"
    assert entry["status_code"] == 202
    assert isinstance(entry["duration_ms"], (int, float))

    combined = "\n".join(formatted_lines)
    assert TEST_API_KEY not in combined
    assert "alice@secret.example" not in combined
    assert "SENSITIVE_SPAN_BODY" not in combined
    assert "SENSITIVE_OUTPUT_BODY" not in combined
    assert "QUERY_SECRET_123" not in combined


async def test_unhandled_exception_returns_500_with_request_id_and_safe_logs(caplog):
    test_app = create_app()

    @test_app.get("/_test_boom")
    async def _boom():
        runtime_secret = "runtime_" + "sensitive_payload_123"
        raise ValueError(f"SQL parameters: {runtime_secret}")

    formatter = JsonLogFormatter()
    transport = httpx.ASGITransport(app=test_app)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/_test_boom", headers={"X-Request-Id": "err-req-42"})

    assert resp.status_code == 500
    assert resp.headers.get("x-request-id") == "err-req-42"
    assert resp.json() == {"detail": "Internal server error", "request_id": "err-req-42"}
    assert "runtime_sensitive_payload_123" not in resp.text

    formatted_lines = [formatter.format(rec) for rec in caplog.records if rec.name.startswith(LOGGER_NAME)]
    parsed = [json.loads(line) for line in formatted_lines]
    err_logs = [entry for entry in parsed if entry.get("event") == "http.unhandled_exception"]
    assert len(err_logs) == 1
    assert err_logs[0]["request_id"] == "err-req-42"
    assert err_logs[0]["error_type"] == "ValueError"
    assert "_boom" in err_logs[0]["stack"]
    assert "runtime_sensitive_payload_123" not in "\n".join(formatted_lines)


def test_init_error_tracking_warns_when_sentry_sdk_missing(monkeypatch, caplog):
    monkeypatch.setattr(observability, "_sentry_enabled", False)
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)
    configure_logging(level="INFO", log_format="json")
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        enabled = init_error_tracking(
            sentry_dsn="https://public@example.invalid/1",
            environment="production",
        )
    assert enabled is False
    assert any(getattr(rec, "event", None) == "observability.sentry_not_installed" for rec in caplog.records)


def test_init_error_tracking_and_scrubber_strips_pii(monkeypatch):
    monkeypatch.setattr(observability, "_sentry_enabled", False)
    captured_init: dict = {}
    fake_sentry = types.SimpleNamespace(
        init=lambda **kwargs: captured_init.update(kwargs),
    )
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sentry)

    enabled = init_error_tracking(
        sentry_dsn="https://public@example.invalid/1",
        environment="production",
        traces_sample_rate=0.05,
    )
    assert enabled is True
    assert captured_init["send_default_pii"] is False
    assert captured_init["environment"] == "production"

    scrubbed = _scrub_sentry_event(
        {
            "user": {"email": "alice@example.com"},
            "request": {
                "data": {"spans": ["secret"]},
                "query_string": "token=abc",
                "cookies": {"session": "xyz"},
                "headers": {
                    "Authorization": "Bearer secret-key",
                    "X-Viewer-Email": "alice@example.com",
                    "X-Request-Id": "req-1",
                },
            },
        },
        {},
    )
    assert "user" not in scrubbed
    assert "data" not in scrubbed["request"]
    assert "query_string" not in scrubbed["request"]
    assert "cookies" not in scrubbed["request"]
    assert scrubbed["request"]["headers"]["Authorization"] == "[Filtered]"
    assert scrubbed["request"]["headers"]["X-Viewer-Email"] == "[Filtered]"
    assert scrubbed["request"]["headers"]["X-Request-Id"] == "req-1"
