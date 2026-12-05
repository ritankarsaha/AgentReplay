from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import httpx
import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import create_async_engine

import app.routers.runs as runs_router
from agentreplay.collector import SpanCollector
from agentreplay.config import Config
from agentreplay.exporter import BackgroundExporter
from agentreplay.span import Span
from app.assertion_spec import AssertionSpec
from app.classifier import ClassificationResult
from app.config import Settings
from app.db import Base, get_db, make_session_factory
from app.main import create_app
from app.models import Incident, Project, Run, SpanModel
from app.rate_limit import RedisRateLimiter
from app.redis_client import _build_redis_client
from app.security import hash_api_key

from .conftest import (
    OTHER_API_KEY,
    OTHER_PROJECT_ID,
    TEST_API_KEY,
    TEST_PROJECT_ID,
    auth_headers,
)
from .test_spans import _span


def _redis_url() -> str:
    return os.environ.get("AGENTREPLAY_TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest_asyncio.fixture
async def real_redis(monkeypatch) -> AsyncIterator[tuple[str, str]]:
    url = _redis_url()
    prefix = f"agentreplay:test:{uuid.uuid4().hex}"
    client = _build_redis_client(url, 1.0)
    try:
        await client.ping()
    except Exception as exc:
        await client.aclose()
        pytest.skip(f"Real Redis server unavailable at {url}: {exc}")

    monkeypatch.setenv("AGENTREPLAY_INGEST_REDIS_URL", url)
    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_REDIS_PREFIX", prefix)
    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_closed")
    try:
        yield url, prefix
    finally:
        cursor = 0
        while True:
            cursor, keys = await client.scan(cursor=cursor, match=f"{prefix}*", count=500)
            if keys:
                await client.delete(*keys)
            if cursor == 0:
                break
        await client.aclose()


@pytest_asyncio.fixture
async def shared_db(tmp_path: Path):
    db_file = tmp_path / "shared_multi_instance.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = make_session_factory(engine)
    async with session_factory() as session:
        session.add(
            Project(
                id=TEST_PROJECT_ID,
                name="Test Project",
                api_key_hash=hash_api_key(TEST_API_KEY),
                owner_email="owner@example.com",
            )
        )
        session.add(
            Project(
                id=OTHER_PROJECT_ID,
                name="Other Project",
                api_key_hash=hash_api_key(OTHER_API_KEY),
                owner_email="other@example.com",
                plan="plus",
            )
        )
        session.add(
            Project(
                id="unknown-plan-proj",
                name="Unknown Plan Project",
                api_key_hash=hash_api_key("unknown-plan-key"),
                owner_email="u@example.com",
                plan="nonexistent-tier",
            )
        )
        await session.commit()

    async def _get_db():
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    try:
        yield _get_db, session_factory
    finally:
        await engine.dispose()


def _make_instance_client(app_instance) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_instance),
        base_url="http://test-instance",
    )


async def test_two_instances_share_counters_and_affect_each_other(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, _ = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "3")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "100")

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        assert (await c1.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202
        assert (await c2.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202
        assert (await c1.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202

        blocked_on_2 = await c2.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
        assert blocked_on_2.status_code == 429
        retry_after = int(blocked_on_2.headers["retry-after"])
        assert 1 <= retry_after <= 60

        other_ok = await c2.post(
            "/v1/spans",
            json={"spans": [_span(run_id="other-r")]},
            headers=auth_headers(OTHER_API_KEY),
        )
        assert other_ok.status_code == 202

    await app1.state.rate_limiter.aclose()
    await app2.state.rate_limiter.aclose()


async def test_concurrent_requests_across_instances_cannot_bypass_limit(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, _ = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "5")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "100")

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        tasks = [
            (c1 if i % 2 == 0 else c2).post(
                "/v1/spans",
                json={"spans": [_span(run_id=f"conc-{i}")]},
                headers=auth_headers(),
            )
            for i in range(20)
        ]
        responses = await asyncio.gather(*tasks)

    statuses = [r.status_code for r in responses]
    assert statuses.count(202) == 5
    assert statuses.count(429) == 15
    for r in responses:
        if r.status_code == 429:
            assert int(r.headers["retry-after"]) >= 1

    await app1.state.rate_limiter.aclose()
    await app2.state.rate_limiter.aclose()


async def test_counters_and_spend_survive_application_restart(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.05")

    async with session_factory() as db:
        for rid in ("run-restart-1", "run-restart-2"):
            db.add(
                Run(
                    id=rid,
                    project_id=TEST_PROJECT_ID,
                    started_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                    status="failure",
                    classification_status="done",
                    failure_class="other",
                    diagnosis={"text": "diag"},
                )
            )
            db.add(
                SpanModel(
                    id=str(uuid.uuid4()),
                    run_id=rid,
                    parent_id=None,
                    type="tool",
                    name="search",
                    input={"q": "x"},
                    output={"ok": False},
                    error=None,
                    started_at=datetime.now(timezone.utc),
                    duration_ms=1.0,
                    fingerprint="fp",
                )
            )
        await db.commit()

    async def fake_generate(run, db, settings):
        return AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="r",
            model="muse-spark-1.3",
            usage={"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000, "cost_usd": 5.5},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", fake_generate)

    app_before = create_app(redis_url=url)
    app_before.dependency_overrides[get_db] = get_db_override
    async with _make_instance_client(app_before) as c_before:
        assert (await c_before.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202
        assert (await c_before.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202
        assert (await c_before.post("/v1/runs/run-restart-1/assertion-spec", headers=auth_headers())).status_code == 200
    await app_before.state.rate_limiter.aclose()
    await app_before.state.spend_guard.aclose()

    app_restarted = create_app(redis_url=url)
    app_restarted.dependency_overrides[get_db] = get_db_override
    async with _make_instance_client(app_restarted) as c_after:
        ingest_after = await c_after.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
        assert ingest_after.status_code == 429
        llm_after = await c_after.post("/v1/runs/run-restart-2/assertion-spec", headers=auth_headers())
        assert llm_after.status_code == 429
        assert int(llm_after.headers["retry-after"]) >= 1
    await app_restarted.state.rate_limiter.aclose()
    await app_restarted.state.spend_guard.aclose()


async def test_per_ip_and_per_plan_quotas_across_real_redis_instances(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, _ = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_TRUSTED_PROXIES", "127.0.0.1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "5")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv(
        "AGENTREPLAY_INGEST_PLAN_QUOTAS_JSON",
        json.dumps(
            {
                "plus": {
                    "ingest_rate_limit_per_min": 4,
                    "ingest_ip_rate_limit_per_min": 10,
                }
            }
        ),
    )

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        ip_a = {"X-Forwarded-For": "198.51.100.5"}
        ip_b = {"X-Forwarded-For": "198.51.100.6"}
        assert (await c1.post("/v1/spans", json={"spans": [_span(run_id="ip-a-1")]}, headers={**auth_headers(TEST_API_KEY), **ip_a})).status_code == 202
        assert (await c2.post("/v1/spans", json={"spans": [_span(run_id="ip-a-2")]}, headers={**auth_headers("unknown-plan-key"), **ip_a})).status_code == 202
        ip_blocked = await c1.post("/v1/spans", json={"spans": [_span(run_id="ip-a-3")]}, headers={**auth_headers(TEST_API_KEY), **ip_a})
        assert ip_blocked.status_code == 429

        for i in range(4):
            res = await c2.post(
                "/v1/spans",
                json={"spans": [_span(run_id=f"plus-run-{i}")]},
                headers={**auth_headers(OTHER_API_KEY), **ip_b},
            )
            assert res.status_code == 202
        plus_limited = await c1.post(
            "/v1/spans",
            json={"spans": [_span(run_id="plus-run-4")]},
            headers={**auth_headers(OTHER_API_KEY), **ip_b},
        )
        assert plus_limited.status_code == 429

    await app1.state.rate_limiter.aclose()
    await app2.state.rate_limiter.aclose()


async def test_concurrent_llm_spend_caps_across_instances_prevent_overspend(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_IP_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.04")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_SPEND_RESERVE_OUTPUT_TOKENS", "500")

    async with session_factory() as db:
        for i in range(6):
            rid = f"run-conc-spend-{i}"
            db.add(
                Run(
                    id=rid,
                    project_id=TEST_PROJECT_ID,
                    started_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                    status="failure",
                    classification_status="done",
                    failure_class="other",
                    diagnosis={"text": "diag"},
                )
            )
            db.add(
                SpanModel(
                    id=str(uuid.uuid4()),
                    run_id=rid,
                    parent_id=None,
                    type="tool",
                    name="search",
                    input={"q": "x"},
                    output={"ok": False},
                    error=None,
                    started_at=datetime.now(timezone.utc),
                    duration_ms=1.0,
                    fingerprint="fp",
                )
            )
        await db.commit()

    calls = 0

    async def slow_generate(run, db, settings):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="r",
            model="muse-spark-1.3",
            usage={"prompt_tokens": 1000, "completion_tokens": 200, "cost_usd": 0.0021},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", slow_generate)

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        responses = await asyncio.gather(
            *[
                (c1 if i % 2 == 0 else c2).post(
                    f"/v1/runs/run-conc-spend-{i}/assertion-spec",
                    headers=auth_headers(),
                )
                for i in range(6)
            ]
        )

    ok_count = sum(1 for r in responses if r.status_code == 200)
    limited_count = sum(1 for r in responses if r.status_code == 429)
    assert ok_count == 2
    assert limited_count == 4
    assert calls == 2
    spent = await app1.state.spend_guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID)
    assert spent == pytest.approx(0.0042)
    assert spent <= 0.04

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()


async def test_daily_spend_cap_for_classify_and_generate_test_across_real_redis_instances(
    real_redis, shared_db, monkeypatch
):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_CLASSIFIER_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_IP_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")

    async with session_factory() as db:
        db.add(
            Run(
                id="run-cls-1",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        db.add(
            Incident(
                id="inc-real-1",
                project_id=TEST_PROJECT_ID,
                run_id="run-cls-1",
                kind="failure",
                status="open",
            )
        )
        db.add(
            Run(
                id="run-gt-1",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="done",
                failure_class="other",
                diagnosis={"text": "diag"},
            )
        )
        db.add(
            SpanModel(
                id=str(uuid.uuid4()),
                run_id="run-gt-1",
                parent_id=None,
                type="tool",
                name="search",
                input={"q": "x"},
                output={"ok": False},
                error=None,
                started_at=datetime.now(timezone.utc),
                duration_ms=1.0,
                fingerprint="fp",
            )
        )
        await db.commit()

    import app.routers.govern as govern_router

    async def fake_classify(run_id, db, settings):
        run = await db.get(Run, run_id)
        run.classification_status = "done"
        run.failure_class = "other"
        run.diagnosis = {
            "text": "ok",
            "model": "muse-spark-1.3",
            "usage": {"prompt_tokens": 10_000, "completion_tokens": 5_000, "cost_usd": 0.03375},
        }
        await db.commit()

    monkeypatch.setattr(govern_router, "classify_run_async", fake_classify)

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        r_cls = await c1.post("/v1/incidents/inc-real-1/classify", headers=auth_headers())
        assert r_cls.status_code == 200

        r_gt = await c2.post(
            "/v1/runs/run-gt-1/generate-test",
            json={"entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert r_gt.status_code == 429
        assert int(r_gt.headers["retry-after"]) >= 1

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()


async def test_unpriced_call_cap_and_cached_api_rate_limit_across_real_redis_instances(
    real_redis, shared_db, monkeypatch
):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "anthropic")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP", "2")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_RATE_LIMIT_PER_MIN", "4")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_IP_RATE_LIMIT_PER_MIN", "100")

    async with session_factory() as db:
        for rid in ("run-u-1", "run-u-2", "run-u-3"):
            db.add(
                Run(
                    id=rid,
                    project_id=TEST_PROJECT_ID,
                    started_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                    status="failure",
                    classification_status="done",
                    failure_class="other",
                    diagnosis={"text": "diag"},
                )
            )
        db.add(
            Run(
                id="run-cached-real",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="done",
                failure_class="other",
                diagnosis={
                    "text": "diag",
                    "assertion_spec": {
                        "must_call_tools": ["search"],
                        "must_not_call_tools": [],
                        "max_steps": None,
                        "no_exception": True,
                        "rationale": "cached",
                        "model": "claude-sonnet-4-6",
                    },
                },
            )
        )
        await db.commit()

    async def fake_generate(run, db, settings):
        return AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="r",
            model="claude-sonnet-4-6",
            usage={"prompt_tokens": 100, "completion_tokens": 50},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", fake_generate)

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        assert (await c1.post("/v1/runs/run-u-1/assertion-spec", headers=auth_headers())).status_code == 200
        assert (await c2.post("/v1/runs/run-u-2/assertion-spec", headers=auth_headers())).status_code == 200
        blocked_unpriced = await c1.post("/v1/runs/run-u-3/assertion-spec", headers=auth_headers())
        assert blocked_unpriced.status_code == 429

        cached_ok = await c2.post(
            "/v1/runs/run-cached-real/generate-test",
            json={"entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert cached_ok.status_code == 200
        cached_limited = await c1.post(
            "/v1/runs/run-cached-real/generate-test",
            json={"entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert cached_limited.status_code == 429

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()


async def test_default_20_call_unpriced_cap_concurrent_across_instances(
    real_redis, shared_db, monkeypatch
):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "anthropic")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_RATE_LIMIT_PER_MIN", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_IP_RATE_LIMIT_PER_MIN", "100")
    monkeypatch.delenv("AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP", raising=False)

    async with session_factory() as db:
        for i in range(25):
            rid = f"run-default-u-{i}"
            db.add(
                Run(
                    id=rid,
                    project_id=TEST_PROJECT_ID,
                    started_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                    status="failure",
                    classification_status="done",
                    failure_class="other",
                    diagnosis={"text": "diag"},
                )
            )
        await db.commit()

    async def fake_generate(run, db, settings):
        await asyncio.sleep(0.02)
        if run.id.endswith("-0") or run.id.endswith("-1"):
            raise RuntimeError("simulated provider failure")
        return AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="r",
            model="claude-sonnet-4-6",
            usage={"prompt_tokens": 50, "completion_tokens": 25},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", fake_generate)

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        responses = await asyncio.gather(
            *[
                (c1 if i % 2 == 0 else c2).post(
                    f"/v1/runs/run-default-u-{i}/assertion-spec",
                    headers=auth_headers(),
                )
                for i in range(25)
            ],
            return_exceptions=True,
        )

    ok_count = sum(1 for r in responses if not isinstance(r, BaseException) and r.status_code == 200)
    err_count = sum(1 for r in responses if isinstance(r, RuntimeError))
    limited_count = sum(1 for r in responses if not isinstance(r, BaseException) and r.status_code == 429)
    assert ok_count + err_count == 20
    assert limited_count == 5
    assert await app1.state.spend_guard.get_daily_unpriced_calls(project_id=TEST_PROJECT_ID) == 20

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()


async def test_real_redis_window_expiration_and_accurate_retry_after(real_redis):
    url, _ = real_redis
    settings = Settings(redis_url=url)
    limiter = RedisRateLimiter(redis_url=url)

    await limiter.check("exp-test", limit=1, window_seconds=1.2, settings=settings)
    with pytest.raises(Exception) as excinfo:
        await limiter.check("exp-test", limit=1, window_seconds=1.2, settings=settings)
    assert excinfo.value.status_code == 429
    assert int(excinfo.value.headers["Retry-After"]) in (1, 2)

    await asyncio.sleep(1.3)
    await limiter.check("exp-test", limit=1, window_seconds=1.2, settings=settings)
    await limiter.aclose()


def test_exporter_retries_real_429_retry_after_from_real_redis_rate_limiter(real_redis, shared_db, monkeypatch):
    url, _ = real_redis
    get_db_override, _ = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "100")

    app1 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override

    async def _post_asgi(request: httpx.Request) -> httpx.Response:
        async with _make_instance_client(app1) as ac:
            resp = await ac.request(
                method=request.method,
                url=str(request.url.raw_path.decode("ascii")),
                content=request.content,
                headers=dict(request.headers),
            )
            return httpx.Response(
                status_code=resp.status_code,
                headers=list(resp.headers.items()),
                content=resp.content,
            )

    def sync_handler(request: httpx.Request) -> httpx.Response:
        return asyncio.run(_post_asgi(request))

    transport = httpx.MockTransport(sync_handler)
    client = httpx.Client(base_url="http://agentreplay.test", transport=transport)

    config = Config(api_key=TEST_API_KEY, project_id=TEST_PROJECT_ID, enabled=True)
    collector = SpanCollector()
    collector.add(
        Span(
            id=str(uuid.uuid4()),
            run_id="exp-real-1",
            parent_id=None,
            type="llm",
            name="chat",
            input={},
            output={},
            error=None,
            started_at=datetime.now(timezone.utc),
            duration_ms=1.0,
            fingerprint="fp",
        )
    )
    exporter = BackgroundExporter(
        config,
        collector=collector,
        client=client,
        max_retries=2,
        base_backoff=0.05,
        max_retry_after=0.05,
    )
    exporter.flush()

    seen_statuses = []

    def tracking_handler(request: httpx.Request) -> httpx.Response:
        resp = asyncio.run(_post_asgi(request))
        seen_statuses.append(resp.status_code)
        if len(seen_statuses) == 1:
            asyncio.run(app1.state.rate_limiter.reset())
        return resp

    collector2 = SpanCollector()
    collector2.add(
        Span(
            id=str(uuid.uuid4()),
            run_id="exp-real-2",
            parent_id=None,
            type="llm",
            name="chat",
            input={},
            output={},
            error=None,
            started_at=datetime.now(timezone.utc),
            duration_ms=1.0,
            fingerprint="fp",
        )
    )
    exporter2 = BackgroundExporter(
        config,
        collector=collector2,
        client=httpx.Client(base_url="http://agentreplay.test", transport=httpx.MockTransport(tracking_handler)),
        max_retries=2,
        base_backoff=0.01,
        max_retry_after=0.02,
    )
    exporter2.flush()

    assert seen_statuses == [429, 202]
    assert collector2.get_all() == []
    asyncio.run(app1.state.rate_limiter.aclose())


async def test_concurrent_multi_instance_reservations_missing_usage_and_settlement_with_real_redis(
    real_redis, shared_db, monkeypatch
):
    url, _ = real_redis
    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    guard1 = app1.state.spend_guard
    guard2 = app2.state.spend_guard

    async def try_reserve(g, reserve_usd: float):
        try:
            return await g.reserve(
                project_id=TEST_PROJECT_ID,
                cap_usd=0.05,
                reserve_usd=reserve_usd,
                is_unpriced=False,
                unpriced_call_cap=20,
                model="muse-spark-1.3",
            )
        except Exception:
            return None

    results = await asyncio.gather(
        *[try_reserve(guard1 if i % 2 == 0 else guard2, 0.02) for i in range(6)]
    )
    reserved = [r for r in results if r is not None]
    assert len(reserved) == 2

    await guard1.settle(reserved[0], None, provider_called=True)
    assert await guard2.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.04)

    await guard2.settle(reserved[1], 0.003, provider_called=True)
    assert await guard1.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.023)

    from app.spend import SpendReservation

    redis_cli = guard1._pool.get_client()
    prior_day = reserved[0].day_index - 1
    spend_key = guard1._key(TEST_PROJECT_ID, Settings(redis_url=url))
    await redis_cli.hset(spend_key, str(prior_day), "20000")
    inflight_old_day = SpendReservation(
        project_id=TEST_PROJECT_ID,
        day_index=prior_day,
        reserved_microusd=20000,
        is_unpriced=False,
    )
    await guard1.settle(inflight_old_day, 0.005, provider_called=True)
    assert int(await redis_cli.hget(spend_key, str(prior_day))) == 5000
    assert await guard2.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.023)

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()


async def test_regression_cases_direct_spend_cap_across_real_redis_instances(
    real_redis, shared_db, monkeypatch
):
    url, _ = real_redis
    get_db_override, session_factory = shared_db
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_IP_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")

    async with session_factory() as db:
        for rid, with_spec in (("run-rr-1", False), ("run-rr-2", False), ("run-rr-cached", True)):
            diag = {"text": "diag", "failure_class": "other"}
            if with_spec:
                diag["assertion_spec"] = {
                    "must_call_tools": ["search"],
                    "must_not_call_tools": [],
                    "max_steps": 3,
                    "no_exception": True,
                    "rationale": "cached",
                    "model": "muse-spark-1.3",
                }
            db.add(
                Run(
                    id=rid,
                    project_id=TEST_PROJECT_ID,
                    started_at=datetime.now(timezone.utc),
                    last_seen_at=datetime.now(timezone.utc),
                    status="failure",
                    classification_status="done",
                    failure_class="other",
                    diagnosis=diag,
                )
            )
            db.add(
                SpanModel(
                    id=str(uuid.uuid4()),
                    run_id=rid,
                    parent_id=None,
                    type="tool",
                    name="search",
                    input={"q": "x"},
                    output={"ok": False},
                    error=None,
                    started_at=datetime.now(timezone.utc),
                    duration_ms=1.0,
                    fingerprint="fp",
                )
            )
        await db.commit()

    from app import meta as meta_module

    def fake_meta_tool(**kwargs):
        return meta_module.MetaToolResult(
            arguments={
                "must_call_tools": ["search"],
                "must_not_call_tools": [],
                "max_steps": 3,
                "no_exception": True,
                "semantic_rubric": None,
                "rationale": "r",
            },
            prompt_tokens=0,
            completion_tokens=0,
            reasoning_tokens=0,
            cost_usd=None,
        )

    monkeypatch.setattr(meta_module, "call_meta_tool", fake_meta_tool)

    app1 = create_app(redis_url=url)
    app2 = create_app(redis_url=url)
    app1.dependency_overrides[get_db] = get_db_override
    app2.dependency_overrides[get_db] = get_db_override

    async with _make_instance_client(app1) as c1, _make_instance_client(app2) as c2:
        r1 = await c1.post(
            "/v1/regression-cases",
            json={"run_id": "run-rr-1", "entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert r1.status_code == 201

        r2 = await c2.post(
            "/v1/regression-cases",
            json={"run_id": "run-rr-2", "entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert r2.status_code == 429
        assert int(r2.headers["retry-after"]) >= 1

        r_cached = await c2.post(
            "/v1/regression-cases",
            json={"run_id": "run-rr-cached", "entrypoint": "mod.path:fn"},
            headers=auth_headers(),
        )
        assert r_cached.status_code == 201

    await app1.state.rate_limiter.aclose()
    await app1.state.spend_guard.aclose()
    await app2.state.rate_limiter.aclose()
    await app2.state.spend_guard.aclose()
