from __future__ import annotations

import base64
import dataclasses
import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from app import trust
from app.db import Base, make_session_factory
from app.models import Agent, Incident, Project, RegressionCase, Run, SpanModel, TrustScore
from app.security import hash_api_key

from .conftest import OTHER_API_KEY, TEST_PROJECT_ID, auth_headers
from .test_govern import AGENT_ID, PUBLIC_KEY, _span


def _synthetic_public_key(seed: int) -> str:
    return base64.urlsafe_b64encode(bytes([seed]) * 32).rstrip(b"=").decode("ascii")


async def _register_agent(client, *, name: str = "flight-bot", public_key: str = PUBLIC_KEY, headers=None) -> str:
    resp = await client.post(
        "/v1/agents",
        json={"name": name, "public_key": public_key},
        headers=headers or auth_headers(),
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_case(client, *, activate: bool = True, headers=None) -> str:
    hdrs = headers or auth_headers()
    created = await client.post(
        "/v1/regression-cases/capture-production",
        json={
            "entrypoint": "mod.path:fn",
            "recorded_input": {"q": "book flight"},
            "title": "enforce spend cap",
        },
        headers=hdrs,
    )
    assert created.status_code == 201
    case_id = created.json()["id"]
    if activate:
        activated = await client.patch(
            f"/v1/regression-cases/{case_id}",
            json={"status": "active"},
            headers=hdrs,
        )
        assert activated.status_code == 200
    return case_id


async def _upload_result(client, case_id: str, *, trials: int, passes: int, verdict: str, headers=None):
    resp = await client.post(
        f"/v1/regression-cases/{case_id}/results",
        json={"trials": trials, "passes": passes, "verdict": verdict},
        headers=headers or auth_headers(),
    )
    assert resp.status_code == 201
    return resp.json()


async def test_regression_result_upload_recomputes_trust_without_client_call(client):
    """Acceptance test (#150): uploading a regression result changes trust without any client POST /trust."""
    agent_id = await _register_agent(client)
    assert agent_id == AGENT_ID
    h = auth_headers()

    allow = {"decision": "allow", "details": {"agent_id": agent_id}}
    deny = {"decision": "deny", "details": {"agent_id": agent_id}}
    await client.post("/v1/spans", json={"spans": [_span("ok-run", "policy", "search_flights", output=allow)]}, headers=h)
    await client.post(
        "/v1/spans",
        json={
            "spans": [
                _span("bad-run", "policy", "wire_money", output=deny),
                _span("bad-run", "alert", "agentreplay.halt", input_={"kind": "scope_violation", "agent_id": agent_id}),
            ]
        },
        headers=h,
    )

    after_halt_resp = await client.get(f"/v1/agents/{agent_id}/trust", headers=h)
    assert after_halt_resp.status_code == 200
    after_halt = after_halt_resp.json()
    assert after_halt["score"] == 635
    assert after_halt["band"] == "standard"
    assert after_halt["components"]["cap_inr"] == 6000
    assert after_halt["trigger_run_id"] == "bad-run"

    case_id = await _create_case(client, activate=True, headers=h)
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)

    after_fail_resp = await client.get(f"/v1/agents/{agent_id}/trust", headers=h)
    assert after_fail_resp.status_code == 200
    after_fail = after_fail_resp.json()
    assert after_fail["score"] == 470
    assert after_fail["band"] == "restricted"
    assert after_fail["components"]["cap_inr"] == 0
    assert after_fail["trigger_run_id"] == f"regression:{case_id}"

    await _upload_result(client, case_id, trials=3, passes=3, verdict="pass", headers=h)

    after_pass_resp = await client.get(f"/v1/agents/{agent_id}/trust", headers=h)
    assert after_pass_resp.status_code == 200
    after_pass = after_pass_resp.json()
    assert after_pass["score"] == 635
    assert after_pass["band"] == "standard"
    assert after_pass["components"]["cap_inr"] == 6000
    assert after_pass["trigger_run_id"] == f"regression:{case_id}"


async def test_failing_regression_result_lowers_client_seeded_score(client):
    """#150 acceptance in isolation: the score changes on result upload alone, with no client recompute."""
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)
    seeded = await client.post(
        f"/v1/agents/{agent_id}/trust",
        json={"score": 710, "band": "trusted", "components": {"cap_inr": 15000}, "trigger_run_id": "seed:client"},
        headers=h,
    )
    assert seeded.status_code == 201

    case_id = await _create_case(client, activate=True, headers=h)
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)

    latest = (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).json()
    assert latest["trigger_run_id"] == f"regression:{case_id}"
    assert latest["score"] < 710
    assert latest["components"]["regression_pass_rate"] == 0.0


async def test_regression_result_recomputes_all_project_agents_and_isolates_tenants(client):
    h = auth_headers()
    other = auth_headers(OTHER_API_KEY)
    agent_a = await _register_agent(client, name="bot-a", public_key=_synthetic_public_key(1), headers=h)
    agent_b = await _register_agent(client, name="bot-b", public_key=_synthetic_public_key(2), headers=h)
    foreign_agent = await _register_agent(client, name="other-bot", public_key=_synthetic_public_key(3), headers=other)

    case_id = await _create_case(client, activate=True, headers=h)
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)

    for aid in (agent_a, agent_b):
        resp = await client.get(f"/v1/agents/{aid}/trust", headers=h)
        assert resp.status_code == 200
        body = resp.json()
        assert body["trigger_run_id"] == f"regression:{case_id}"
        assert body["components"]["regression_pass_rate"] == 0.0

    assert (await client.get(f"/v1/agents/{foreign_agent}/trust", headers=other)).status_code == 404


async def test_regression_result_on_inactive_case_does_not_recompute(client):
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)
    case_id = await _create_case(client, activate=False, headers=h)
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)

    assert (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).status_code == 404


async def test_run_failure_transition_recomputes_but_ok_batch_does_not(client):
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)

    ok_span = _span(
        "run-f", "policy", "search_flights", output={"decision": "allow", "details": {"agent_id": agent_id}}
    )
    assert (await client.post("/v1/spans", json={"spans": [ok_span]}, headers=h)).status_code == 202
    assert (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).status_code == 404

    fail_span = _span("run-f", "checkpoint", "agentreplay.fail", input_={"failure_class": "tool_error"})
    assert (await client.post("/v1/spans", json={"spans": [fail_span]}, headers=h)).status_code == 202

    latest = (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).json()
    assert latest["trigger_run_id"] == "run-f"
    assert latest["components"]["recent_failure_rate"] == 1.0
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 1

    # A later normal span on an already-failed run must not re-trigger recomputation.
    late_ok = _span("run-f", "tool", "cleanup")
    assert (await client.post("/v1/spans", json={"spans": [late_ok]}, headers=h)).status_code == 202
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 1


async def test_failed_recompute_does_not_fail_span_ingest(client, monkeypatch):
    real = trust.compute_trust

    def boom(**kwargs):
        # Fail at INSERT (score is NOT NULL) so the savepoint rollback, not just the except, is exercised.
        return dataclasses.replace(real(**kwargs), score=None)

    monkeypatch.setattr(trust, "compute_trust", boom)
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)
    policy = _span("run-x", "policy", "search_flights", output={"decision": "allow", "details": {"agent_id": agent_id}})
    fail_span = _span("run-x", "checkpoint", "agentreplay.fail", input_={"failure_class": "tool_error"})

    resp = await client.post("/v1/spans", json={"spans": [policy, fail_span]}, headers=h)
    assert resp.status_code == 202
    assert resp.json()["accepted"] == 2
    assert (await client.get("/v1/runs/run-x", headers=h)).status_code == 200
    assert (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).status_code == 404


async def test_recompute_is_idempotent_on_duplicate_halt_and_unchanged_regression(client):
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)
    halt_batch = [
        _span(
            "run-dup",
            "policy",
            "wire_money",
            span_id=str(uuid.uuid4()),
            output={"decision": "deny", "details": {"agent_id": agent_id}},
        ),
        _span(
            "run-dup",
            "alert",
            "agentreplay.halt",
            span_id=str(uuid.uuid4()),
            input_={"kind": "scope_violation", "agent_id": agent_id},
        ),
    ]

    assert (await client.post("/v1/spans", json={"spans": halt_batch}, headers=h)).status_code == 202
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 1

    # Exact duplicate halt batch produces no second trust_scores row.
    assert (await client.post("/v1/spans", json={"spans": halt_batch}, headers=h)).status_code == 202
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 1

    case_id = await _create_case(client, activate=True, headers=h)
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 2

    # Unchanged regression result upload skips inserting a duplicate consecutive row.
    await _upload_result(client, case_id, trials=3, passes=0, verdict="fail", headers=h)
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 2


async def test_unregistered_or_foreign_agent_id_in_spans_is_ignored(client):
    h = auth_headers()
    other = auth_headers(OTHER_API_KEY)
    foreign_agent = await _register_agent(client, name="other-bot", public_key=_synthetic_public_key(9), headers=other)

    batch = [
        _span(
            "run-unknown",
            "policy",
            "wire_money",
            output={"decision": "deny", "details": {"agent_id": "agt_unregistered"}},
        ),
        _span(
            "run-unknown",
            "alert",
            "agentreplay.halt",
            input_={"kind": "scope_violation", "agent_id": "agt_unregistered"},
        ),
        _span(
            "run-foreign",
            "policy",
            "wire_money",
            output={"decision": "deny", "details": {"agent_id": foreign_agent}},
        ),
        _span(
            "run-foreign",
            "alert",
            "agentreplay.halt",
            input_={"kind": "scope_violation", "agent_id": foreign_agent},
        ),
    ]
    assert (await client.post("/v1/spans", json={"spans": batch}, headers=h)).status_code == 202
    assert (await client.get(f"/v1/agents/{foreign_agent}/trust", headers=other)).status_code == 404


async def test_golden_trust_vectors_are_deterministic():
    from app.models import TestResult as RegressionTestResult
    from app.trust import recompute_agent_trust

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = make_session_factory(engine)
    fixed_now = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)

    try:
        async with session_factory() as session:
            session.add(
                Project(id=TEST_PROJECT_ID, name="Golden", api_key_hash=hash_api_key("golden-key"))
            )
            session.add_all(
                [
                    Agent(id="agt_clean", project_id=TEST_PROJECT_ID, name="clean", public_key=_synthetic_public_key(10)),
                    Agent(id="agt_mixed", project_id=TEST_PROJECT_ID, name="mixed", public_key=_synthetic_public_key(11)),
                ]
            )
            await session.flush()

            # Vector 1: clean baseline (0 runs, 0 violations, no active cases).
            clean = await recompute_agent_trust(
                session, project_id=TEST_PROJECT_ID, agent_id="agt_clean", trigger_run_id="seed:init", now=fixed_now
            )
            assert clean.score == 795
            assert clean.band == "trusted"
            assert clean.components == {
                "recent_failure_rate": 0.0,
                "regression_pass_rate": 1.0,
                "scope_violation_penalty": 0.0,
                "history_factor": 0.0,
                "composite": 0.9,
                "cap_inr": 15000,
            }
            repeat_clean = await recompute_agent_trust(
                session, project_id=TEST_PROJECT_ID, agent_id="agt_clean", trigger_run_id="seed:init", now=fixed_now
            )
            assert repeat_clean.id == clean.id

            # Vector 2: 1 ok run + 1 halted run + 1 fresh scope violation at fixed_now.
            session.add_all(
                [
                    Run(id="g-ok", project_id=TEST_PROJECT_ID, started_at=fixed_now, last_seen_at=fixed_now, status="ok"),
                    Run(id="g-bad", project_id=TEST_PROJECT_ID, started_at=fixed_now, last_seen_at=fixed_now, status="halted"),
                    SpanModel(
                        id="sp-ok",
                        run_id="g-ok",
                        type="policy",
                        name="search",
                        input={},
                        output={"decision": "allow", "details": {"agent_id": "agt_mixed"}},
                        started_at=fixed_now,
                        duration_ms=1.0,
                    ),
                    SpanModel(
                        id="sp-bad",
                        run_id="g-bad",
                        type="policy",
                        name="wire",
                        input={},
                        output={"decision": "deny", "details": {"agent_id": "agt_mixed"}},
                        started_at=fixed_now,
                        duration_ms=1.0,
                    ),
                    Incident(
                        id="inc-bad",
                        project_id=TEST_PROJECT_ID,
                        run_id="g-bad",
                        agent_id="agt_mixed",
                        kind="scope_violation",
                        severity="high",
                        status="open",
                        created_at=fixed_now,
                    ),
                ]
            )
            await session.flush()

            mixed = await recompute_agent_trust(
                session, project_id=TEST_PROJECT_ID, agent_id="agt_mixed", trigger_run_id="g-bad", now=fixed_now
            )
            assert mixed.score == 635
            assert mixed.band == "standard"
            assert mixed.components == {
                "recent_failure_rate": 0.5,
                "regression_pass_rate": 1.0,
                "scope_violation_penalty": 0.5,
                "history_factor": 0.0952,
                "composite": 0.6095,
                "cap_inr": 6000,
            }

            # Vector 3: active failing regression case drops the score deterministically to 470.
            session.add(
                RegressionCase(
                    id="case-golden",
                    project_id=TEST_PROJECT_ID,
                    title="golden case",
                    entrypoint="mod:fn",
                    tool_spans=[],
                    status="active",
                )
            )
            session.add(
                RegressionTestResult(
                    id="res-golden",
                    case_id="case-golden",
                    trials=3,
                    passes=0,
                    pass_rate=0.0,
                    verdict="fail",
                    details=[],
                    created_at=fixed_now,
                    judged_at=fixed_now,
                )
            )
            await session.flush()

            regressed = await recompute_agent_trust(
                session,
                project_id=TEST_PROJECT_ID,
                agent_id="agt_mixed",
                trigger_run_id="regression:case-golden",
                now=fixed_now,
            )
            assert regressed.score == 470
            assert regressed.band == "restricted"
            assert regressed.components == {
                "recent_failure_rate": 0.5,
                "regression_pass_rate": 0.0,
                "scope_violation_penalty": 0.5,
                "history_factor": 0.0952,
                "composite": 0.3095,
                "cap_inr": 0,
            }

            all_rows = (await session.execute(TrustScore.__table__.select())).all()
            assert len(all_rows) == 3
    finally:
        await engine.dispose()


async def test_client_record_trust_still_works_after_server_recompute(client):
    h = auth_headers()
    agent_id = await _register_agent(client, headers=h)
    # Halt alert alone, no policy span: the halt payload's agent_id must trigger the recompute.
    batch = [
        _span("run-c", "alert", "agentreplay.halt", input_={"kind": "scope_violation", "agent_id": agent_id}),
    ]
    assert (await client.post("/v1/spans", json={"spans": batch}, headers=h)).status_code == 202

    manual = await client.post(
        f"/v1/agents/{agent_id}/trust",
        json={"score": 710, "band": "trusted", "components": {"cap_inr": 15000}, "trigger_run_id": "seed:manual"},
        headers=h,
    )
    assert manual.status_code == 201
    assert (await client.get(f"/v1/agents/{agent_id}/trust", headers=h)).json()["score"] == 710
    assert len((await client.get(f"/v1/agents/{agent_id}/trust/history", headers=h)).json()) == 2
