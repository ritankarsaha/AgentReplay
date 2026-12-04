"""Phase 1 of ingest observability: request ids, structured logs, no payloads.

The load-bearing tests are the SENTINEL ones: a unique string is planted in every
place customer data could leak from (span payloads, exception messages, log
arguments, unknown `extra` keys) and must never appear in rendered log output.
"""
from __future__ import annotations

import io
import json
import logging
import re

import pytest

from app import deps
from app.db import get_db
from app.errors import safe_error
from app.main import app
from app.observability import (
    LOG_FIELDS,
    JsonFormatter,
    TextFormatter,
    bind,
    configure_logging,
    log_context,
)

from .conftest import TEST_PROJECT_ID, auth_headers
from .test_classifier import _make_failed_run, db_session  # noqa: F401  (fixture reuse)
from .test_failure_detection import _fail_span, _span

SENTINEL = "SECRET-PAYLOAD-7f3a9c"


@pytest.fixture
def log_stream():
    """Capture everything the root logger emits, rendered by the production JsonFormatter."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield stream
    root.removeHandler(handler)
    root.setLevel(previous)


def _records(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _access(stream: io.StringIO) -> list[dict]:
    return [r for r in _records(stream) if r["msg"] == "request"]


# --- request ids -------------------------------------------------------------
async def test_generated_request_id_is_returned(client):
    resp = await client.get("/healthz")
    rid = resp.headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{32}", rid)


async def test_valid_inbound_request_id_is_echoed(client):
    resp = await client.get("/healthz", headers={"X-Request-ID": "trace-abc_123-XYZ"})
    assert resp.headers["x-request-id"] == "trace-abc_123-XYZ"


@pytest.mark.parametrize("bad", ["short", "has space in it!!", "<script>alert(1)</script>", "x" * 65, "a" * 7])
async def test_malformed_inbound_request_id_is_replaced(client, bad):
    resp = await client.get("/healthz", headers={"X-Request-ID": bad})
    rid = resp.headers["x-request-id"]
    assert rid != bad
    assert re.fullmatch(r"[0-9a-f]{32}", rid)


async def test_request_ids_are_unique_per_request(client):
    a = (await client.get("/healthz")).headers["x-request-id"]
    b = (await client.get("/healthz")).headers["x-request-id"]
    assert a != b


async def test_request_id_present_on_auth_failure_404_and_413(client):
    assert "x-request-id" in (await client.get("/v1/runs")).headers  # 401
    assert "x-request-id" in (await client.get("/no/such/route")).headers  # 404
    too_big = await client.post(
        "/v1/spans", content=b"x" * 5_000_001, headers={"Content-Type": "application/json"}
    )
    assert too_big.status_code == 413
    assert "x-request-id" in too_big.headers  # rejected before routing, still stamped


# --- access log --------------------------------------------------------------
async def test_access_log_uses_route_template_and_project(client, log_stream):
    resp = await client.get("/v1/runs/run-does-not-exist", headers=auth_headers())
    assert resp.status_code == 404
    (line,) = _access(log_stream)
    assert line["route"] == "/v1/runs/{run_id}"  # template, never the raw id
    assert line["method"] == "GET"
    assert line["status"] == 404
    assert line["level"] == "WARNING"
    assert line["project_id"] == TEST_PROJECT_ID  # bound at the auth boundary
    assert line["request_id"] == resp.headers["x-request-id"]
    assert line["duration_ms"] >= 0
    assert "run-does-not-exist" not in json.dumps(line)


async def test_unmatched_paths_share_one_route_label(client, log_stream):
    await client.get("/scanner/probe/1")
    await client.get("/scanner/probe/2")
    assert {r["route"] for r in _access(log_stream)} == {"unmatched"}


async def test_query_string_is_never_logged(client, log_stream):
    await client.get(f"/v1/runs?limit=1&secret={SENTINEL}", headers=auth_headers())
    assert SENTINEL not in log_stream.getvalue()


async def test_health_probe_is_debug_not_info(client, log_stream):
    await client.get("/healthz")
    (line,) = _access(log_stream)
    assert line["level"] == "DEBUG"


async def test_every_line_is_json_with_only_allowlisted_keys(client, log_stream):
    await client.get("/v1/runs", headers=auth_headers())
    await client.get("/healthz")
    records = _records(log_stream)
    assert records
    for rec in records:
        assert set(rec) <= set(LOG_FIELDS)
        assert {"ts", "level", "logger", "msg"} <= set(rec)
        assert rec["ts"].endswith("Z")


# --- the no-payload guarantee ------------------------------------------------
def _spans_with_sentinel() -> dict:
    payload = {"prompt": SENTINEL, "tool_io": SENTINEL}
    fail = _fail_span(run_id="run-s", reason=SENTINEL, error={"message": SENTINEL})
    return {
        "spans": [
            _span(run_id="run-s", input_=payload, error={"type": "X", "message": SENTINEL}),
            fail,
        ]
    }


async def test_ingest_never_logs_span_payloads(client, log_stream):
    resp = await client.post("/v1/spans", json=_spans_with_sentinel(), headers=auth_headers())
    assert resp.status_code == 202
    assert SENTINEL not in log_stream.getvalue()


async def test_enqueue_failure_logs_class_only(client, log_stream, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "k")  # classifier "configured"

    def broker_down(run_id):
        raise ConnectionError(f"redis://:{SENTINEL}@broker:6379 refused")

    monkeypatch.setattr("app.routers.spans.enqueue_classification", broker_down)
    resp = await client.post("/v1/spans", json=_spans_with_sentinel(), headers=auth_headers())
    assert resp.status_code == 202  # ingestion must survive a dead broker

    (event,) = [r for r in _records(log_stream) if r["msg"] == "classification_enqueue_failed"]
    assert event["error_type"] == "ConnectionError"
    assert event["run_id"] == "run-s"
    assert event["level"] == "WARNING"
    assert SENTINEL not in log_stream.getvalue()


async def test_unhandled_exception_is_500_with_request_id_and_no_message(client, log_stream):
    async def broken_db():
        raise ValueError(f"constraint violated for row {SENTINEL}")
        yield  # pragma: no cover  (makes this an async generator like get_db)

    app.dependency_overrides[get_db] = broken_db
    resp = await client.get("/v1/runs", headers=auth_headers())

    assert resp.status_code == 500
    body = resp.json()
    assert body == {"detail": "Internal server error", "request_id": resp.headers["x-request-id"]}

    records = _records(log_stream)
    (err,) = [r for r in records if r["msg"] == "unhandled_exception"]
    assert err["error_type"] == "ValueError"
    assert err["error_location"]  # frames, for debugging without the message
    assert err["request_id"] == body["request_id"]
    (access,) = [r for r in records if r["msg"] == "request"]
    assert access["status"] == 500 and access["level"] == "ERROR"
    assert SENTINEL not in log_stream.getvalue()
    assert SENTINEL not in resp.text


# --- formatter guarantees ----------------------------------------------------
def test_log_args_are_not_interpolated_for_our_loggers(log_stream):
    logging.getLogger("agentreplay.ingest.test").info("event %s", SENTINEL)
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert rec["msg"] == "event %s"
    assert SENTINEL not in log_stream.getvalue()


def test_unknown_extra_keys_are_dropped(log_stream):
    logging.getLogger("agentreplay.ingest.test").info(
        "evt", extra={"prompt": SENTINEL, "run_id": "r-1", "response": {"text": SENTINEL}}
    )
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert rec["run_id"] == "r-1"
    assert "prompt" not in rec and "response" not in rec
    assert SENTINEL not in log_stream.getvalue()


def test_non_primitive_extra_values_are_reduced_to_type_name(log_stream):
    logging.getLogger("agentreplay.ingest.test").info("evt", extra={"run_id": {"text": SENTINEL}})
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert rec["run_id"] == "dict"
    assert SENTINEL not in log_stream.getvalue()


def test_third_party_log_args_are_not_interpolated(log_stream):
    logging.getLogger("celery.app.trace").info("Task failed: %r", {"args": SENTINEL})
    assert SENTINEL not in log_stream.getvalue()


def test_uvicorn_lifecycle_lines_stay_readable(log_stream):
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 42)
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "uvicorn.error"]
    assert rec["msg"] == "Started server process [42]"


def test_exc_info_yields_class_and_frames_never_message_or_traceback(log_stream):
    try:
        raise KeyError(SENTINEL)
    except KeyError:
        logging.getLogger("agentreplay.ingest.test").error("boom", exc_info=True)
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert rec["error_type"] == "KeyError"
    assert "test_observability_logs.py" in rec["error_location"]
    assert "Traceback" not in log_stream.getvalue()
    assert SENTINEL not in log_stream.getvalue()


def test_control_characters_cannot_forge_log_lines(log_stream):
    logging.getLogger("agentreplay.ingest.test").info("evt", extra={"run_id": 'a"\n{"msg":"forged"}'})
    lines = log_stream.getvalue().strip().splitlines()
    assert len(lines) == 1  # still exactly one record
    assert json.loads(lines[0])["msg"] == "evt"


def test_long_values_are_truncated(log_stream):
    logging.getLogger("agentreplay.ingest.test").info("m" * 5000, extra={"run_id": "r" * 5000})
    (rec,) = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert len(rec["msg"]) <= 300 and len(rec["run_id"]) <= 200


def test_text_formatter_renders_same_allowlisted_fields():
    record = logging.LogRecord("agentreplay.ingest.test", logging.INFO, __file__, 1, "evt", (), None)
    record.run_id = "r-1"
    record.prompt = SENTINEL
    line = TextFormatter().format(record)
    assert "evt" in line and "run_id=r-1" in line
    assert SENTINEL not in line


# --- context binding ---------------------------------------------------------
def test_log_context_stamps_ids_and_does_not_leak_after_exit(log_stream):
    log = logging.getLogger("agentreplay.ingest.test")
    with log_context(task="agentreplay.classify_run", run_id="run-9"):
        bind(project_id="proj-1", prompt=SENTINEL)  # non-allowlisted key ignored
        log.info("inside")
    log.info("outside")
    inside, outside = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.test"]
    assert (inside["task"], inside["run_id"], inside["project_id"]) == (
        "agentreplay.classify_run", "run-9", "proj-1",
    )
    assert not ({"task", "run_id", "project_id"} & set(outside))
    assert SENTINEL not in log_stream.getvalue()


def test_bind_outside_a_context_is_a_noop():
    bind(project_id="p")  # must not raise


def test_classify_task_binds_ids_and_logs_failure_without_message(log_stream, monkeypatch):
    from app import tasks

    async def failing(run_id):
        raise RuntimeError(f"llm said {SENTINEL}")

    monkeypatch.setattr(tasks, "_run", failing)
    with pytest.raises(RuntimeError):
        tasks.classify_run_task.run("run-77")

    recs = [r for r in _records(log_stream) if r["logger"] == "agentreplay.ingest.tasks"]
    assert [r["msg"] for r in recs] == ["task_started", "task_failed"]
    assert all(r["run_id"] == "run-77" and r["task"] == "agentreplay.classify_run" for r in recs)
    assert recs[1]["error_type"] == "RuntimeError"
    assert SENTINEL not in log_stream.getvalue()


# --- configure_logging -------------------------------------------------------
def test_configure_logging_is_idempotent():
    root = logging.getLogger()
    configure_logging("json", "INFO")
    configure_logging("text", "WARNING")
    ours = [h for h in root.handlers if getattr(h, "_agentreplay_handler", False)]
    assert len(ours) == 1
    assert isinstance(ours[0].formatter, TextFormatter)
    assert root.level == logging.WARNING
    configure_logging("json", "INFO")  # restore for the rest of the suite
    assert isinstance(
        [h for h in root.handlers if getattr(h, "_agentreplay_handler", False)][0].formatter,
        JsonFormatter,
    )


# --- safe_error --------------------------------------------------------------
def test_safe_error_keeps_class_and_message():
    assert safe_error(RuntimeError("anthropic api exploded")) == "RuntimeError: anthropic api exploded"


def test_safe_error_without_message_is_class_name():
    assert safe_error(KeyError()) == "KeyError"
    assert safe_error(ValueError("   ")) == "ValueError"


def test_safe_error_collapses_newlines_and_control_chars():
    out = safe_error(ValueError("line1\nline2\r\n\tline3\x00end"))
    assert out == "ValueError: line1 line2 line3 end"


def test_safe_error_truncates_to_limit():
    out = safe_error(ValueError("x" * 5000))
    assert len(out) <= 200
    assert out.startswith("ValueError: xxx") and out.endswith("…")
    assert len(safe_error(ValueError("x" * 5000), limit=50)) <= 50


def test_safe_error_never_truncates_the_class_name_away():
    class VeryLongExceptionNameForTesting(Exception):
        pass

    out = safe_error(VeryLongExceptionNameForTesting("msg"), limit=10)
    assert out.startswith("VeryLongExceptionNameForTesting")


async def test_classifier_stores_sanitised_error(db_session):
    from app.classifier import classify_run_async
    from app.config import Settings
    from app.models import Run

    await _make_failed_run(db_session)

    def boom(*args):
        raise RuntimeError("upstream said:\n" + "A" * 2000)

    await classify_run_async("run-1", db_session, Settings(), classify_fn=boom)
    run = await db_session.get(Run, "run-1")
    error = run.diagnosis["error"]
    assert error.startswith("RuntimeError: upstream said: AAA")
    assert "\n" not in error and len(error) <= 200
