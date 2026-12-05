from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.classifier import ClassificationResult, classify_run_async
from app.config import Settings
from app.db import get_db
from app.main import app

from .conftest import TEST_PROJECT_ID, auth_headers


def _span(
    *,
    run_id: str = "run-1",
    span_id: Optional[str] = None,
    type_: str = "llm",
    name: str = "anthropic.messages.create",
    started_at: Optional[datetime] = None,
    fingerprint: str = "fp-1",
    input_: Optional[dict] = None,
    error: Optional[dict] = None,
) -> dict:
    """Builds a payload matching `agentreplay.span.Span.to_dict()` — the SDK wire format."""
    return {
        "id": span_id or str(uuid.uuid4()),
        "run_id": run_id,
        "parent_id": None,
        "type": type_,
        "name": name,
        "input": input_ if input_ is not None else {"model": "claude-3", "messages": []},
        "output": {"id": "msg_1"},
        "error": error,
        "started_at": (started_at or datetime.now(timezone.utc)).isoformat(),
        "duration_ms": 5.0,
        "fingerprint": fingerprint,
    }


def _fail_span(
    *,
    run_id: str = "run-1",
    span_id: Optional[str] = None,
    started_at: Optional[datetime] = None,
    reason: str = "agent crashed",
    failure_class: Optional[str] = None,
    pointed_span_id: Optional[str] = None,
    error: Optional[dict] = None,
) -> dict:
    """Builds an `agentreplay.fail()` span — must match `agentreplay/fail.py`'s shape."""
    payload = {"reason": reason}
    if failure_class is not None:
        payload["failure_class"] = failure_class
    if pointed_span_id is not None:
        payload["span_id"] = pointed_span_id
    return _span(
        run_id=run_id,
        span_id=span_id,
        type_="checkpoint",
        name="agentreplay.fail",
        started_at=started_at,
        fingerprint="fp-fail",
        input_=payload,
        error=error,
    )


async def test_fail_span_marks_run_as_failure(client):
    spans = [_span(run_id="run-fail-1"), _fail_span(run_id="run-fail-1")]
    resp = await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": spans}, headers=auth_headers()
    )
    assert resp.status_code == 202

    resp = await client.get("/v1/runs/run-fail-1", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"


async def test_fail_span_sets_failure_class_and_culprit_span(client):
    fail_span = _fail_span(
        run_id="run-fail-2",
        span_id="fail-span-id",
        failure_class="tool_error_unexpected_output",
        pointed_span_id="culprit-span-id",
    )
    resp = await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [fail_span]},
        headers=auth_headers(),
    )
    assert resp.status_code == 202

    resp = await client.get("/v1/runs/run-fail-2", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"
    assert body["failure_class"] == "tool_error_unexpected_output"
    assert body["root_span_id"] == "culprit-span-id"


async def test_fail_span_without_explicit_span_id_uses_fail_span_itself(client):
    fail_span = _fail_span(run_id="run-fail-3", span_id="fail-span-only")
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [fail_span]},
        headers=auth_headers(),
    )

    resp = await client.get("/v1/runs/run-fail-3", headers=auth_headers())
    body = resp.json()
    assert body["root_span_id"] == "fail-span-only"


async def test_status_escalation_is_one_way(client):
    """Once a run is `failure`, a later normal batch can never flip it back to `ok`."""
    base = datetime.now(timezone.utc)
    fail_batch = [_fail_span(run_id="run-sticky", started_at=base)]
    ok_batch = [_span(run_id="run-sticky", started_at=base + timedelta(seconds=5))]

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": fail_batch}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": ok_batch}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-sticky", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"
    assert len(body["spans"]) == 2


async def test_normal_batch_leaves_run_status_ok(client):
    spans = [_span(run_id="run-healthy")]
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": spans}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-healthy", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "ok"
    assert body["failure_class"] is None
    assert body["root_span_id"] is None


async def test_only_checkpoint_type_with_exact_name_triggers_failure(client):
    """A span merely *named* "agentreplay.fail" but of a different type must not trigger."""
    decoy = _span(run_id="run-decoy", type_="tool", name="agentreplay.fail")
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [decoy]}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-decoy", headers=auth_headers())
    assert resp.json()["status"] == "ok"


async def test_latest_fail_span_in_batch_wins_for_failure_class(client):
    base = datetime.now(timezone.utc)
    spans = [
        _fail_span(run_id="run-multi-fail", started_at=base, failure_class="first_class"),
        _fail_span(
            run_id="run-multi-fail",
            started_at=base + timedelta(seconds=1),
            failure_class="second_class",
        ),
    ]
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": spans}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-multi-fail", headers=auth_headers())
    assert resp.json()["failure_class"] == "second_class"


async def test_fail_span_across_two_batches_still_marks_failure(client):
    base = datetime.now(timezone.utc)
    ok_first = [_span(run_id="run-late-fail", started_at=base)]
    fail_second = [_fail_span(run_id="run-late-fail", started_at=base + timedelta(seconds=5))]

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": ok_first}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": fail_second}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-late-fail", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"
    assert len(body["spans"]) == 2


async def test_fail_span_with_error_payload_round_trips(client):
    fail_span = _fail_span(
        run_id="run-fail-error",
        error={"type": "ValueError", "message": "boom"},
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [fail_span]}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-fail-error", headers=auth_headers())
    body = resp.json()
    fail_span_out = next(s for s in body["spans"] if s["name"] == "agentreplay.fail")
    assert fail_span_out["error"] == {"type": "ValueError", "message": "boom"}


async def test_older_out_of_order_fail_batch_does_not_overwrite_newer_marker(client):
    base = datetime.now(timezone.utc)
    newer = [
        _fail_span(
            run_id="run-ooo-old-late",
            span_id="fail-new",
            started_at=base + timedelta(seconds=10),
            failure_class="newer_class",
            pointed_span_id="newer-culprit",
        )
    ]
    older = [
        _fail_span(
            run_id="run-ooo-old-late",
            span_id="fail-old",
            started_at=base,
            failure_class="older_class",
            pointed_span_id="older-culprit",
        )
    ]

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": newer}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": older}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-ooo-old-late", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"
    assert body["failure_class"] == "newer_class"
    assert body["root_span_id"] == "newer-culprit"


async def test_newer_out_of_order_fail_batch_replaces_older_marker_atomically(client):
    """A newer explicit marker replaces both failure_class and root_span_id as one unit."""
    base = datetime.now(timezone.utc)
    older = [
        _fail_span(
            run_id="run-ooo-new-late",
            span_id="fail-old",
            started_at=base,
            failure_class="older_class",
            pointed_span_id="older-culprit",
        )
    ]
    newer_without_class = [
        _fail_span(
            run_id="run-ooo-new-late",
            span_id="fail-new",
            started_at=base + timedelta(seconds=10),
            failure_class=None,
            pointed_span_id="newer-culprit",
        )
    ]

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": older}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": newer_without_class},
        headers=auth_headers(),
    )

    resp = await client.get("/v1/runs/run-ooo-new-late", headers=auth_headers())
    body = resp.json()
    assert body["status"] == "failure"
    assert body["failure_class"] is None
    assert body["root_span_id"] == "newer-culprit"


async def test_retry_of_older_or_same_fail_batch_does_not_replace_newer_marker(client):
    base = datetime.now(timezone.utc)
    newer = [
        _fail_span(
            run_id="run-ooo-retry",
            span_id="fail-new",
            started_at=base + timedelta(seconds=10),
            failure_class="newer_class",
            pointed_span_id="newer-culprit",
        )
    ]
    older = [
        _fail_span(
            run_id="run-ooo-retry",
            span_id="fail-old",
            started_at=base,
            failure_class="older_class",
            pointed_span_id="older-culprit",
        )
    ]

    for batch in (newer, older, older, newer):
        resp = await client.post(
            "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": batch}, headers=auth_headers()
        )
        assert resp.status_code == 202

    resp = await client.get("/v1/runs/run-ooo-retry", headers=auth_headers())
    body = resp.json()
    assert body["failure_class"] == "newer_class"
    assert body["root_span_id"] == "newer-culprit"
    assert len(body["spans"]) == 2


async def test_equal_timestamp_fail_batches_preserve_incumbent_marker(client):
    """Stable ties: equal-timestamp batches and partial retries do not displace the incumbent."""
    ts = datetime.now(timezone.utc)
    first_in_tie = _fail_span(
        run_id="run-tie-batch",
        span_id="fail-tie-1",
        started_at=ts,
        failure_class="first_class",
        pointed_span_id="culprit-1",
    )
    second_in_tie = _fail_span(
        run_id="run-tie-batch",
        span_id="fail-tie-2",
        started_at=ts,
        failure_class="second_class",
        pointed_span_id="culprit-2",
    )

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [first_in_tie]}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [second_in_tie]}, headers=auth_headers()
    )

    resp = await client.get("/v1/runs/run-tie-batch", headers=auth_headers())
    body = resp.json()
    assert body["failure_class"] == "first_class"
    assert body["root_span_id"] == "culprit-1"

    # Retrying an earlier fail span from a same-timestamp multi-fail batch keeps the batch winner.
    same_ts_early = _fail_span(
        run_id="run-tie-retry",
        span_id="fail-same-a",
        started_at=ts,
        failure_class="early_in_batch",
        pointed_span_id="culprit-a",
    )
    same_ts_late = _fail_span(
        run_id="run-tie-retry",
        span_id="fail-same-b",
        started_at=ts,
        failure_class="late_in_batch",
        pointed_span_id="culprit-b",
    )
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [same_ts_early, same_ts_late]},
        headers=auth_headers(),
    )
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [same_ts_early]},
        headers=auth_headers(),
    )

    retry_body = (await client.get("/v1/runs/run-tie-retry", headers=auth_headers())).json()
    assert retry_body["failure_class"] == "late_in_batch"
    assert retry_body["root_span_id"] == "culprit-b"


async def test_mixed_timezone_offsets_compare_fail_markers_in_utc(client):
    plus_0530 = timezone(timedelta(hours=5, minutes=30))
    early_utc_late_wall = datetime(2026, 6, 1, 12, 0, 0, tzinfo=plus_0530)  # 06:30 UTC
    later_utc = datetime(2026, 6, 1, 8, 0, 0, tzinfo=timezone.utc)  # 08:00 UTC

    early_span = _fail_span(
        run_id="run-tz-order",
        span_id="fail-early-utc",
        started_at=early_utc_late_wall,
        failure_class="earlier_utc",
        pointed_span_id="culprit-early",
    )
    later_span = _fail_span(
        run_id="run-tz-order",
        span_id="fail-later-utc",
        started_at=later_utc,
        failure_class="later_utc",
        pointed_span_id="culprit-late",
    )

    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [later_span]}, headers=auth_headers()
    )
    await client.post(
        "/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": [early_span]}, headers=auth_headers()
    )

    body = (await client.get("/v1/runs/run-tz-order", headers=auth_headers())).json()
    assert body["failure_class"] == "later_utc"
    assert body["root_span_id"] == "culprit-late"


async def test_late_fail_batch_does_not_overwrite_classifier_verdict(client):
    base = datetime.now(timezone.utc)
    culprit_span = _span(run_id="run-classified", span_id="culprit-from-trace", started_at=base)
    initial_fail = _fail_span(
        run_id="run-classified",
        span_id="fail-initial",
        started_at=base + timedelta(seconds=1),
        failure_class="explicit_initial",
        pointed_span_id="fail-initial",
    )
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [culprit_span, initial_fail]},
        headers=auth_headers(),
    )

    db_gen = app.dependency_overrides[get_db]()
    session = await anext(db_gen)
    try:
        await classify_run_async(
            "run-classified",
            session,
            Settings(),
            classify_fn=lambda *_: ClassificationResult(
                failure_class="tool_execution_error",
                culprit_span_id="culprit-from-trace",
                diagnosis="tool output broke schema",
                suggested_assertion={"type": "no_exception"},
                model="test-model",
                backend="test-backend",
            ),
        )
    finally:
        await db_gen.aclose()

    newer_late_fail = _fail_span(
        run_id="run-classified",
        span_id="fail-late-explicit",
        started_at=base + timedelta(seconds=30),
        failure_class="late_explicit",
        pointed_span_id="late-culprit",
    )
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [newer_late_fail]},
        headers=auth_headers(),
    )

    body = (await client.get("/v1/runs/run-classified", headers=auth_headers())).json()
    assert body["classification_status"] == "done"
    assert body["failure_class"] == "tool_execution_error"
    assert body["root_span_id"] == "culprit-from-trace"
