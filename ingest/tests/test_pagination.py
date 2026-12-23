from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.db import get_db
from app.main import app

from .conftest import OTHER_API_KEY, TEST_PROJECT_ID, auth_headers, viewer_headers
from .test_spans import _span


async def _collect_pages(client, url: str, *, headers: dict, limit: int = 2) -> tuple[list[dict], int | None]:
    items: list[dict] = []
    cursor: str | None = None
    total_count: int | None = None
    seen_cursors: set[str] = set()
    sep = "&" if "?" in url else "?"
    while True:
        page_url = f"{url}{sep}limit={limit}&envelope=true"
        if cursor is None:
            page_url += "&include_total=true"
        else:
            page_url += f"&cursor={cursor}"
        resp = await client.get(page_url, headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "items" in body and "next_cursor" in body
        if cursor is None:
            total_count = body["total_count"]
        items.extend(body["items"])
        next_cursor = body["next_cursor"]
        if not next_cursor:
            break
        assert next_cursor not in seen_cursors
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return items, total_count


async def test_runs_cursor_pagination_handles_ties_and_concurrent_inserts(client):
    same_ts = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    # 4 runs sharing the exact same started_at, plus 1 older run.
    for run_id, ts in [
        ("run-a", same_ts),
        ("run-b", same_ts),
        ("run-c", same_ts),
        ("run-d", same_ts),
        ("run-old", same_ts - timedelta(seconds=10)),
    ]:
        resp = await client.post(
            "/v1/spans",
            json={"project_id": TEST_PROJECT_ID, "spans": [_span(run_id=run_id, started_at=ts)]},
            headers=auth_headers(),
        )
        assert resp.status_code == 202

    # First page via envelope=true & include_total=true.
    page1 = await client.get("/v1/runs?limit=2&envelope=true&include_total=true", headers=auth_headers())
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["total_count"] == 5
    assert [r["id"] for r in body1["items"]] == ["run-d", "run-c"]
    assert body1["next_cursor"] is not None

    # Concurrent insert of a newer run while paging must not shift or duplicate page 2.
    await client.post(
        "/v1/spans",
        json={
            "project_id": TEST_PROJECT_ID,
            "spans": [_span(run_id="run-new", started_at=same_ts + timedelta(seconds=5))],
        },
        headers=auth_headers(),
    )

    page2 = await client.get(f"/v1/runs?limit=2&cursor={body1['next_cursor']}", headers=auth_headers())
    assert page2.status_code == 200
    body2 = page2.json()
    assert [r["id"] for r in body2["items"]] == ["run-b", "run-a"]
    assert body2["next_cursor"] is not None
    assert body2["total_count"] is None

    page3 = await client.get(f"/v1/runs?limit=2&cursor={body2['next_cursor']}", headers=auth_headers())
    assert page3.status_code == 200
    body3 = page3.json()
    assert [r["id"] for r in body3["items"]] == ["run-old"]
    assert body3["next_cursor"] is None


async def test_runs_legacy_default_sets_deprecation_headers(client):
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [_span(run_id="run-1")]},
        headers=auth_headers(),
    )
    resp = await client.get("/v1/runs", headers=auth_headers())
    assert resp.status_code == 200
    assert "runs" in resp.json()
    assert "items" not in resp.json()
    assert resp.headers.get("deprecation") == "true"
    assert "envelope=true" in resp.headers.get("link", "")


async def test_spans_per_run_cursor_pagination_and_include_spans_flag(client):
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    spans = [
        _span(run_id="run-spans", span_id="s-1", started_at=t0),
        _span(run_id="run-spans", span_id="s-2", started_at=t0),
        _span(run_id="run-spans", span_id="s-3", started_at=t0 + timedelta(seconds=1)),
        _span(run_id="run-spans", span_id="s-4", started_at=t0 + timedelta(seconds=2)),
        _span(run_id="run-spans", span_id="s-5", started_at=t0 + timedelta(seconds=3)),
    ]
    await client.post("/v1/spans", json={"project_id": TEST_PROJECT_ID, "spans": spans}, headers=auth_headers())

    detail_no_spans = await client.get("/v1/runs/run-spans?include_spans=false", headers=auth_headers())
    assert detail_no_spans.status_code == 200
    assert detail_no_spans.json()["spans"] == []

    items, total = await _collect_pages(client, "/v1/runs/run-spans/spans", headers=auth_headers(), limit=2)
    assert total == 5
    assert [s["id"] for s in items] == ["s-1", "s-2", "s-3", "s-4", "s-5"]

    other = await client.get("/v1/runs/run-spans/spans", headers=auth_headers(OTHER_API_KEY))
    assert other.status_code == 404


async def test_incidents_and_filings_cursor_pagination_and_legacy_default(client):
    h = auth_headers()
    for i in range(4):
        s = _span(run_id=f"run-h-{i}", type_="alert", name="agentreplay.halt", span_id=f"inc-h-{i}")
        s["input"] = {"kind": "scope_violation"}
        await client.post("/v1/spans", json={"spans": [s]}, headers=h)

    legacy_incidents = await client.get("/v1/incidents", headers=h)
    assert legacy_incidents.status_code == 200
    assert isinstance(legacy_incidents.json(), list)
    assert legacy_incidents.headers.get("deprecation") == "true"

    inc_items, inc_total = await _collect_pages(client, "/v1/incidents", headers=h, limit=2)
    assert inc_total == 4
    assert len({i["id"] for i in inc_items}) == 4

    inc_id = inc_items[0]["id"]
    for filing_type in ("dispute", "claim"):
        resp = await client.post(
            f"/v1/incidents/{inc_id}/filings",
            json={"type": filing_type, "packet": {"k": filing_type}, "trace_hash": "a" * 64},
            headers=h,
        )
        assert resp.status_code == 201

    legacy_filings = await client.get(f"/v1/incidents/{inc_id}/filings", headers=h)
    assert isinstance(legacy_filings.json(), list)
    assert legacy_filings.headers.get("deprecation") == "true"

    filing_items, filing_total = await _collect_pages(
        client, f"/v1/incidents/{inc_id}/filings", headers=h, limit=1
    )
    assert filing_total == 2
    assert [f["type"] for f in filing_items] == ["claim", "dispute"]


async def test_model_runs_cursor_pagination(client):
    h = auth_headers()
    await client.post("/v1/spans", json={"spans": [_span(run_id="run-mr")]}, headers=h)
    payload = [
        {"source_run_id": "run-mr", "span_id": "s1", "model": f"m-{i}", "verdict": "ok"}
        for i in range(5)
    ]
    assert (await client.post("/v1/model-runs", json={"runs": payload}, headers=h)).status_code == 201

    legacy = await client.get("/v1/model-runs", headers=h)
    assert isinstance(legacy.json(), list)
    assert legacy.headers.get("deprecation") == "true"

    items, total = await _collect_pages(client, "/v1/model-runs?source_run_id=run-mr", headers=h, limit=2)
    assert total == 5
    assert {r["model"] for r in items} == {f"m-{i}" for i in range(5)}


async def test_regression_cases_and_results_cursor_pagination(client):
    h = auth_headers()
    case_ids: list[str] = []
    for i in range(5):
        resp = await client.post(
            "/v1/regression-cases/capture-production",
            json={"entrypoint": "mod:fn", "title": f"case-{i}"},
            headers=h,
        )
        assert resp.status_code == 201
        cid = resp.json()["id"]
        case_ids.append(cid)
        assert (
            await client.patch(f"/v1/regression-cases/{cid}", json={"status": "active"}, headers=h)
        ).status_code == 200

    legacy_cases = await client.get("/v1/regression-cases?status=active", headers=h)
    assert "cases" in legacy_cases.json()
    assert legacy_cases.headers.get("deprecation") == "true"

    case_items, case_total = await _collect_pages(
        client, "/v1/regression-cases?status=active", headers=h, limit=2
    )
    assert case_total == 5
    assert {c["id"] for c in case_items} == set(case_ids)

    target_id = case_ids[0]
    for i in range(3):
        res = await client.post(
            f"/v1/regression-cases/{target_id}/results",
            json={"trials": 1, "passes": 1, "verdict": "pass", "execution_id": f"exec-{i}"},
            headers=h,
        )
        assert res.status_code == 201

    res_items, res_total = await _collect_pages(
        client, f"/v1/regression-cases/{target_id}/results", headers=h, limit=2
    )
    assert res_total == 3
    assert len({r["id"] for r in res_items}) == 3


async def test_auth_events_cursor_pagination_and_invalid_cursor_rejected(client):
    for i in range(3):
        resp = await client.post(
            "/v1/auth-events",
            json={"email": f"u{i}@example.com", "provider": "google"},
            headers=viewer_headers(),
        )
        assert resp.status_code == 201

    items, total = await _collect_pages(client, "/v1/auth-events", headers=viewer_headers(), limit=2)
    assert total == 3
    assert {e["email"] for e in items} == {"u0@example.com", "u1@example.com", "u2@example.com"}

    # Cross-endpoint cursor reuse or malformed cursor must return 400.
    page1 = await client.get("/v1/auth-events?limit=1&envelope=true", headers=viewer_headers())
    auth_cursor = page1.json()["next_cursor"]
    assert auth_cursor is not None

    bad_runs_cursor = await client.get(f"/v1/runs?cursor={auth_cursor}", headers=auth_headers())
    assert bad_runs_cursor.status_code == 400

    garbled = await client.get("/v1/runs?cursor=not-valid-base64!!!", headers=auth_headers())
    assert garbled.status_code == 400


async def test_cursor_queries_use_indexes_in_query_plan(client):
    """Verify keyset pagination queries use composite indexes instead of table scans or temp sorts."""
    h = auth_headers()
    await client.post(
        "/v1/spans",
        json={"project_id": TEST_PROJECT_ID, "spans": [_span(run_id="run-qp")]},
        headers=h,
    )

    override = app.dependency_overrides[get_db]
    async for db in override():
        plans = {
            "runs": (
                await db.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM runs "
                        "WHERE project_id = :p AND (started_at, id) < (:ts, :id) "
                        "ORDER BY started_at DESC, id DESC LIMIT 50"
                    ),
                    {"p": TEST_PROJECT_ID, "ts": "2026-12-01 00:00:00", "id": "r1"},
                )
            ).all(),
            "spans": (
                await db.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM spans "
                        "WHERE run_id = :r AND (started_at, id) > (:ts, :id) "
                        "ORDER BY started_at ASC, id ASC LIMIT 50"
                    ),
                    {"r": "run-qp", "ts": "2026-12-01 00:00:00", "id": "s1"},
                )
            ).all(),
            "incidents": (
                await db.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM incidents "
                        "WHERE project_id = :p AND status = :s AND (created_at, id) < (:ts, :id) "
                        "ORDER BY created_at DESC, id DESC LIMIT 50"
                    ),
                    {"p": TEST_PROJECT_ID, "s": "open", "ts": "2026-12-01 00:00:00", "id": "i1"},
                )
            ).all(),
            "cases": (
                await db.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT id FROM regression_cases "
                        "WHERE project_id = :p AND status = :s AND (created_at, id) < (:ts, :id) "
                        "ORDER BY created_at DESC, id DESC LIMIT 50"
                    ),
                    {"p": TEST_PROJECT_ID, "s": "active", "ts": "2026-12-01 00:00:00", "id": "c1"},
                )
            ).all(),
        }
        break

    for name, rows in plans.items():
        joined = " ".join(str(r[-1]) for r in rows)
        assert "INDEX" in joined.upper(), f"{name} plan did not use an index: {joined}"
        assert "TEMP B-TREE" not in joined.upper(), f"{name} plan used a temp sort: {joined}"
