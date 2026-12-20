from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import main as main_module
from app.db import get_db
from app.observability import (
    JsonLogFormatter,
    log_event,
    metrics,
    sanitize_log_fields,
)
from tests.conftest import OTHER_API_KEY, OTHER_PROJECT_ID, TEST_PROJECT_ID, auth_headers


@pytest.fixture(autouse=True)
def _reset_metrics():
    metrics.reset()
    yield
    metrics.reset()


def _make_span(span_id: str, run_id: str, *, payload_secret: str = "top-secret-customer-input") -> dict:
    return {
        "id": span_id,
        "run_id": run_id,
        "parent_id": None,
        "type": "llm",
        "name": "test_llm",
        "input": {"prompt": payload_secret, "api_key": "sk-live-secret"},
        "output": {"text": "sensitive-output"},
        "error": None,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "duration_ms": 12.5,
        "fingerprint": f"fp-{span_id}",
    }


@pytest.mark.asyncio
async def test_request_id_generated_and_echoed(client):
    r1 = await client.get("/healthz")
    assert r1.status_code == 200
    assert r1.headers.get("x-request-id")

    r2 = await client.get("/healthz", headers={"X-Request-ID": "req-custom-123"})
    assert r2.status_code == 200
    assert r2.headers["x-request-id"] == "req-custom-123"


@pytest.mark.asyncio
async def test_invalid_request_id_replaced(client):
    r = await client.get("/healthz", headers={"X-Request-ID": "bad id with spaces\nheader"})
    assert r.status_code == 200
    req_id = r.headers["x-request-id"]
    assert " " not in req_id and "\n" not in req_id
    assert len(req_id) == 32


def test_structured_json_formatter_strips_payload_fields():
    record = logging.LogRecord(
        name="agentreplay.ingest",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="http_request",
        args=(),
        exc_info=None,
    )
    record.fields = {
        "event": "http_request",
        "method": "POST",
        "route": "/v1/spans",
        "status": 202,
        "input": {"prompt": "secret"},
        "output": "secret",
        "spans": [{"id": "s1"}],
        "authorization": "Bearer secret",
        "api_key": "sk-secret",
    }
    formatted = JsonLogFormatter().format(record)
    parsed = json.loads(formatted)

    assert parsed["method"] == "POST"
    assert parsed["route"] == "/v1/spans"
    assert parsed["status"] == 202
    for forbidden in ("input", "output", "spans", "authorization", "api_key"):
        assert forbidden not in parsed

    assert sanitize_log_fields({"ok": 1, "body": "x", "prompt": "y"}) == {"ok": 1}


@pytest.mark.asyncio
async def test_ingest_metrics_and_no_payload_in_logs(client, caplog):
    caplog.set_level(logging.INFO, logger="agentreplay.ingest")
    secret_marker = "super-sensitive-customer-prompt-999"

    ok_resp = await client.post(
        "/v1/spans",
        json={"spans": [_make_span("s1", "r1", payload_secret=secret_marker)]},
        headers=auth_headers(),
    )
    assert ok_resp.status_code == 202

    mismatch_resp = await client.post(
        "/v1/spans",
        json={"project_id": OTHER_PROJECT_ID, "spans": [_make_span("s2", "r2")]},
        headers=auth_headers(),
    )
    assert mismatch_resp.status_code == 403

    foreign_resp = await client.post(
        "/v1/spans",
        json={"spans": [_make_span("s3", "r1")]},
        headers=auth_headers(OTHER_API_KEY),
    )
    assert foreign_resp.status_code == 409

    metrics_resp = await client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "text/plain" in metrics_resp.headers["content-type"]
    body = metrics_resp.text

    assert "agentreplay_spans_ingested_total 1" in body
    assert 'agentreplay_spans_dropped_total{reason="project_mismatch"} 1' in body
    assert 'agentreplay_spans_dropped_total{reason="foreign_run"} 1' in body
    assert 'agentreplay_http_requests_total{method="POST",route="/v1/spans",status="202"} 1' in body
    assert "agentreplay_http_request_duration_seconds_bucket" in body

    combined_logs = " ".join(r.getMessage() + json.dumps(getattr(r, "fields", {})) for r in caplog.records)
    assert secret_marker not in combined_logs
    assert "sk-live-secret" not in combined_logs


@pytest.mark.asyncio
async def test_enqueue_error_increments_metric(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "test-key")

    def _boom(run_id: str) -> None:
        raise RuntimeError("redis down")

    monkeypatch.setattr("app.routers.spans.enqueue_classification", _boom)

    failing_span = {
        "id": "s-fail",
        "run_id": "r-fail",
        "parent_id": None,
        "type": "checkpoint",
        "name": "agentreplay.fail",
        "input": {"reason": "boom"},
        "output": None,
        "error": None,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "duration_ms": 0.0,
        "fingerprint": "fp-fail",
    }

    resp = await client.post(
        "/v1/spans",
        json={"spans": [failing_span]},
        headers=auth_headers(),
    )
    assert resp.status_code == 202
    assert metrics.celery_tasks_total.get(task="agentreplay.classify_run", outcome="enqueue_error") == 1


@pytest.mark.asyncio
async def test_readyz_healthy(client, monkeypatch):
    monkeypatch.setattr(main_module, "probe_redis_broker", lambda url: (True, 7))
    resp = await client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "checks": {"database": "ok", "broker": "ok"}}
    assert metrics.celery_queue_depth.get(queue="celery") == 7


@pytest.mark.asyncio
async def test_readyz_broker_down(client, monkeypatch):
    monkeypatch.setattr(main_module, "probe_redis_broker", lambda url: (False, None))
    resp = await client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json() == {"status": "not_ready", "checks": {"database": "ok", "broker": "error"}}


@pytest.mark.asyncio
async def test_readyz_db_down(client, monkeypatch):
    monkeypatch.setattr(main_module, "probe_redis_broker", lambda url: (True, 0))

    class _BrokenSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db unavailable")

    async def _broken_db() -> AsyncSession:
        yield _BrokenSession()  # type: ignore[misc]

    prev = main_module.app.dependency_overrides.get(get_db)
    main_module.app.dependency_overrides[get_db] = _broken_db
    try:
        resp = await client.get("/readyz")
    finally:
        if prev is not None:
            main_module.app.dependency_overrides[get_db] = prev
        else:
            main_module.app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 503
    assert resp.json() == {"status": "not_ready", "checks": {"database": "error", "broker": "ok"}}


def test_observability_assets_parseable():
    obs_dir = Path(__file__).resolve().parent.parent / "observability"
    dashboard = json.loads((obs_dir / "grafana-dashboard.json").read_text(encoding="utf-8"))
    assert dashboard["panels"]
    alerts_text = (obs_dir / "prometheus-alerts.yml").read_text(encoding="utf-8")
    assert "IngestHighErrorRate" in alerts_text
    assert "IngestNotReady" in alerts_text
    log_event("smoke_check", payload="must-drop")
