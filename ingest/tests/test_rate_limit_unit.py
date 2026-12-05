from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from sqlalchemy import select
from starlette.requests import Request

import app.regression as regression_module
import app.routers.runs as runs_router
from app import assertion_spec as assertion_spec_module
from app import classifier as classifier_module
from app import meta as meta_module
from app.assertion_spec import (
    AssertionSpec,
    assertion_spec_max_tokens_for,
    assertion_spec_prompt_chars,
    generate_with_anthropic,
    generate_with_nim,
)
from app.classifier import (
    ClassificationResult,
    classify_run_async,
    classify_with_anthropic,
    classify_with_nim,
    classifier_max_tokens_for,
    classifier_prompt_chars,
)
from app.config import Settings
from app.db import get_db
from app.deps import get_rate_limiter, get_spend_guard
from app.main import app, create_app
from app.models import Incident, Project, Run, SpanModel
from app.pricing import (
    ProviderResponseError,
    parse_extra_prices,
    reservation_amount_usd,
    usage_cost_usd,
)
from app.quotas import DEFAULT_PLAN, quota_for_plan, quota_for_project
from app.rate_limit import RedisRateLimiter
from app.redis_client import _build_redis_client
from app.security import extract_client_ip
from app.spend import DailySpendGuard, SpendExceededError, SpendUnavailableError

from .conftest import (
    OTHER_API_KEY,
    OTHER_PROJECT_ID,
    TEST_API_KEY,
    TEST_PROJECT_ID,
    auth_headers,
)
from .test_spans import _span


def _asgi_request(*, peer_host: Optional[str] = "10.0.0.10", headers: Optional[list[tuple[bytes, bytes]]] = None) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/spans",
        "headers": headers or [],
        "client": (peer_host, 12345) if peer_host is not None else None,
    }
    return Request(scope)


def test_extract_client_ip_ignores_xff_without_trusted_proxy():
    req = _asgi_request(
        peer_host="203.0.113.9",
        headers=[(b"x-forwarded-for", b"198.51.100.1")],
    )
    assert extract_client_ip(req, "") == "203.0.113.9"
    assert extract_client_ip(req, ["10.0.0.0/8"]) == "203.0.113.9"


def test_extract_client_ip_parses_xff_right_to_left_for_trusted_proxy():
    req = _asgi_request(
        peer_host="10.1.2.3",
        headers=[(b"x-forwarded-for", b"1.1.1.1, 198.51.100.42, 10.2.3.4")],
    )
    assert extract_client_ip(req, ["10.0.0.0/8"]) == "198.51.100.42"


def test_extract_client_ip_handles_malformed_xff_and_ipv4_mapped_ipv6():
    bad_req = _asgi_request(
        peer_host="10.1.2.3",
        headers=[(b"x-forwarded-for", b"198.51.100.42, not-an-ip")],
    )
    assert extract_client_ip(bad_req, ["10.0.0.0/8"]) == "10.1.2.3"

    mapped_req = _asgi_request(
        peer_host="::ffff:10.1.2.3",
        headers=[(b"x-forwarded-for", b"::ffff:198.51.100.77")],
    )
    assert extract_client_ip(mapped_req, ["10.0.0.0/8"]) == "198.51.100.77"
    assert extract_client_ip(_asgi_request(peer_host=None), ["10.0.0.0/8"]) == "unknown"


def test_quotas_centralized_and_unknown_plans_fall_back_safely():
    settings = Settings(
        ingest_rate_limit_per_min=100,
        llm_rate_limit_per_hour=10,
        llm_daily_spend_cap_usd=2.5,
        plan_quotas_json=json.dumps(
            {
                "plus": {
                    "ingest_rate_limit_per_min": 500,
                    "llm_daily_spend_cap_usd": 25.0,
                }
            }
        ),
    )
    default_q = quota_for_plan(None, settings)
    assert default_q.plan == DEFAULT_PLAN
    assert default_q.ingest_rate_limit_per_min == 100
    assert default_q.llm_daily_spend_cap_usd == 2.5

    unknown_q = quota_for_plan("nonexistent-tier", settings)
    assert unknown_q == default_q

    plus_q = quota_for_plan(" PLUS ", settings)
    assert plus_q.plan == "plus"
    assert plus_q.ingest_rate_limit_per_min == 500
    assert plus_q.llm_daily_spend_cap_usd == 25.0
    assert plus_q.llm_rate_limit_per_hour == 10

    proj = Project(id="p1", name="P", api_key_hash="h", plan="plus")
    assert quota_for_project(proj, settings) == plus_q


async def test_ingest_per_ip_rate_limit_with_trusted_proxy_and_spoof_protection(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_IP_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("AGENTREPLAY_INGEST_TRUSTED_PROXIES", "127.0.0.1")

    h1 = {**auth_headers(TEST_API_KEY), "X-Forwarded-For": "203.0.113.10"}
    h2 = {**auth_headers(OTHER_API_KEY), "X-Forwarded-For": "203.0.113.10"}
    h3 = {**auth_headers(TEST_API_KEY), "X-Forwarded-For": "203.0.113.11"}

    assert (await client.post("/v1/spans", json={"spans": [_span()]}, headers=h1)).status_code == 202
    assert (await client.post("/v1/spans", json={"spans": [_span(run_id="r2")]}, headers=h2)).status_code == 202

    blocked = await client.post("/v1/spans", json={"spans": [_span()]}, headers=h1)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    other_ip = await client.post("/v1/spans", json={"spans": [_span()]}, headers=h3)
    assert other_ip.status_code == 202

    monkeypatch.setenv("AGENTREPLAY_INGEST_TRUSTED_PROXIES", "")
    spoof_a = {**auth_headers(TEST_API_KEY), "X-Forwarded-For": "198.51.100.1"}
    spoof_b = {**auth_headers(OTHER_API_KEY), "X-Forwarded-For": "198.51.100.2"}
    spoof_c = {**auth_headers(TEST_API_KEY), "X-Forwarded-For": "198.51.100.3"}
    assert (await client.post("/v1/spans", json={"spans": [_span()]}, headers=spoof_a)).status_code == 202
    assert (await client.post("/v1/spans", json={"spans": [_span(run_id="r3")]}, headers=spoof_b)).status_code == 202
    assert (await client.post("/v1/spans", json={"spans": [_span()]}, headers=spoof_c)).status_code == 429


async def test_sliding_window_retry_after_tracks_oldest_entry(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "2")
    limiter = app.dependency_overrides[get_rate_limiter]()
    fake_redis = limiter._pool._explicit_client
    fake_redis._now_ms_override = 1_700_000_000_000

    assert (await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202
    fake_redis._now_ms_override = 1_700_000_020_000
    assert (await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())).status_code == 202

    fake_redis._now_ms_override = 1_700_000_035_000
    blocked = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "25"

    fake_redis._now_ms_override = 1_700_000_060_000
    allowed_again = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert allowed_again.status_code == 202


async def test_per_plan_quota_enforcement_in_api(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_INGEST_RATE_LIMIT_PER_MIN", "1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_MAX_SPANS_PER_BATCH", "1")
    monkeypatch.setenv(
        "AGENTREPLAY_INGEST_PLAN_QUOTAS_JSON",
        json.dumps({"team": {"ingest_rate_limit_per_min": 5, "max_spans_per_batch": 3}}),
    )

    override = app.dependency_overrides[get_db]
    async for db in override():
        proj = await db.scalar(select(Project).where(Project.id == TEST_PROJECT_ID))
        proj.plan = "team"
        other = await db.scalar(select(Project).where(Project.id == OTHER_PROJECT_ID))
        other.plan = "unknown-plan"
        await db.commit()

    ok_team = await client.post(
        "/v1/spans",
        json={"spans": [_span(), _span(), _span()]},
        headers=auth_headers(TEST_API_KEY),
    )
    assert ok_team.status_code == 202

    too_big_unknown = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="o1"), _span(run_id="o2")]},
        headers=auth_headers(OTHER_API_KEY),
    )
    assert too_big_unknown.status_code == 413


async def _seed_classified_run(run_id: str = "run-llm", *, with_spec: bool = False) -> None:
    override = app.dependency_overrides[get_db]
    async for db in override():
        diagnosis = {"text": "failed", "failure_class": "tool_execution_error"}
        if with_spec:
            diagnosis["assertion_spec"] = {
                "must_call_tools": ["search"],
                "must_not_call_tools": [],
                "max_steps": None,
                "no_exception": True,
                "rationale": "cached",
                "model": "muse-spark-1.3",
            }
        db.add(
            Run(
                id=run_id,
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="done",
                failure_class="tool_execution_error",
                diagnosis=diagnosis,
            )
        )
        db.add(
            SpanModel(
                id=str(uuid.uuid4()),
                run_id=run_id,
                parent_id=None,
                type="tool",
                name="search",
                input={"q": "x"},
                output={"ok": False},
                error=None,
                started_at=datetime.now(timezone.utc),
                duration_ms=2.0,
                fingerprint="fp",
            )
        )
        await db.commit()


async def test_daily_spend_cap_blocks_generate_test_and_cached_spec_bypasses(client, monkeypatch):
    await _seed_classified_run("run-spend-1", with_spec=False)
    await _seed_classified_run("run-spend-2", with_spec=False)
    await _seed_classified_run("run-cached", with_spec=True)

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "test-meta-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.05")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")

    async def fake_generate(run, entrypoint, db, settings):
        from app.testgen import GeneratedTestFiles

        return GeneratedTestFiles(
            run_id=run.id,
            fixture_filename="fixture.py",
            fixture_source="RECORDED_INPUT = {}\nTOOL_SPANS = []\n",
            test_filename="test.py",
            test_source="def test_it(): assert True\n",
            assertion_spec={
                "must_call_tools": ["search"],
                "must_not_call_tools": [],
                "max_steps": None,
                "no_exception": True,
                "rationale": "r",
                "model": "muse-spark-1.3",
                "usage": {"prompt_tokens": 4_000_000, "completion_tokens": 1_000_000, "cost_usd": 9.25},
            },
        )

    monkeypatch.setattr(runs_router, "generate_test_files_for_run", fake_generate)

    first = await client.post(
        "/v1/runs/run-spend-1/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert first.status_code == 200

    blocked = await client.post(
        "/v1/runs/run-spend-2/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    cached = await client.post(
        "/v1/runs/run-cached/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert cached.status_code == 200


async def test_failed_request_releases_spend_reservation_and_meta_error_charges_usage(client, monkeypatch):
    await _seed_classified_run("run-fail-release", with_spec=False)
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "test-meta-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_SPEND_RESERVE_OUTPUT_TOKENS", "500")

    async def boom_unbilled(run, db, settings):
        raise assertion_spec_module.AssertionSpecNotConfigured("no key")

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", boom_unbilled)
    r1 = await client.post("/v1/runs/run-fail-release/assertion-spec", headers=auth_headers())
    assert r1.status_code == 503

    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == 0.0

    async def boom_after_tokens(run, db, settings):
        raise meta_module.MetaResponseError(
            "bad json",
            usage={"prompt_tokens": 1000, "completion_tokens": 400, "cost_usd": 0.00295},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", boom_after_tokens)
    with pytest.raises(meta_module.MetaResponseError):
        await client.post("/v1/runs/run-fail-release/assertion-spec", headers=auth_headers())

    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.00295)


async def test_incident_classify_route_and_worker_enforce_spend_cap(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_CLASSIFIER_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "test-meta-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")

    override = app.dependency_overrides[get_db]
    async for db in override():
        db.add(
            Run(
                id="run-inc-1",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        db.add(
            Incident(
                id="inc-1",
                project_id=TEST_PROJECT_ID,
                run_id="run-inc-1",
                kind="failure",
                status="open",
            )
        )
        db.add(
            Run(
                id="run-inc-2",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        db.add(
            Incident(
                id="inc-2",
                project_id=TEST_PROJECT_ID,
                run_id="run-inc-2",
                kind="failure",
                status="open",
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

    r1 = await client.post("/v1/incidents/inc-1/classify", headers=auth_headers())
    assert r1.status_code == 200

    r2 = await client.post("/v1/incidents/inc-2/classify", headers=auth_headers())
    assert r2.status_code == 429
    assert int(r2.headers["retry-after"]) >= 1

    guard = app.dependency_overrides[get_spend_guard]()
    async for db in override():
        await classify_run_async(
            "run-inc-2",
            db,
            Settings(classifier_backend="meta", meta_api_key="k", llm_daily_spend_cap_usd=0.03),
            classify_fn=lambda *a: pytest.fail("should not invoke LLM over cap"),
            spend_guard=guard,
        )
        run2 = await db.get(Run, "run-inc-2")
        assert run2.classification_status == "error"
        assert "spend cap" in run2.diagnosis["error"].lower()


def test_provider_usage_extraction_for_anthropic_and_nim(monkeypatch):
    class _FakeAnthropicMessages:
        def create(self, **kwargs):
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="tool_use",
                        input={
                            "failure_class": "other",
                            "culprit_span_id": "unknown",
                            "diagnosis": "d",
                            "suggested_assertion": {"type": "structural", "description": "x"},
                            "must_call_tools": [],
                            "must_not_call_tools": [],
                            "max_steps": None,
                            "no_exception": True,
                            "rationale": "r",
                        },
                    )
                ],
                usage=SimpleNamespace(input_tokens=120, output_tokens=45),
            )

    class _FakeAnthropicClient:
        def __init__(self, **kwargs):
            self.messages = _FakeAnthropicMessages()

    import anthropic
    import openai

    monkeypatch.setattr(anthropic, "Anthropic", _FakeAnthropicClient)

    cls_res = classify_with_anthropic("trace", api_key="k", model="claude-sonnet-4-6")
    assert cls_res.usage == {"prompt_tokens": 120, "completion_tokens": 45}
    assert "cost_usd" not in cls_res.usage

    spec_res = generate_with_anthropic("trace", "diag", "other", api_key="k", model="claude-sonnet-4-6")
    assert spec_res.usage == {"prompt_tokens": 120, "completion_tokens": 45}

    class _FakeCompletions:
        def create(self, **kwargs):
            args = json.dumps(
                {
                    "failure_class": "other",
                    "culprit_span_id": "unknown",
                    "diagnosis": "d",
                    "suggested_assertion": {"type": "structural", "description": "x"},
                    "must_call_tools": [],
                    "must_not_call_tools": [],
                    "max_steps": None,
                    "no_exception": True,
                    "rationale": "r",
                }
            )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments=args))]
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=200, completion_tokens=50),
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)

    nim_cls = classify_with_nim("trace", api_key="k", model="meta/llama-3.1-70b-instruct", base_url="http://x")
    assert nim_cls.usage == {"prompt_tokens": 200, "completion_tokens": 50}
    nim_spec = generate_with_nim("trace", "diag", "other", api_key="k", model="meta/llama-3.1-8b-instruct", base_url="http://x")
    assert nim_spec.usage == {"prompt_tokens": 200, "completion_tokens": 50}

    assert usage_cost_usd(cls_res.usage, "claude-sonnet-4-6") is None
    extra = parse_extra_prices('{"claude-sonnet-4-6": [3.0, 15.0]}')
    assert usage_cost_usd(cls_res.usage, "claude-sonnet-4-6", extra_prices=extra) == pytest.approx(
        120 * 3.0 / 1e6 + 45 * 15.0 / 1e6
    )


async def test_redis_failure_policies_for_rate_limiter_and_spend_guard(client, monkeypatch):
    class _BrokenRedis:
        def register_script(self, script_text: str):
            async def _boom(*args, **kwargs):
                raise RedisConnectionError("redis down")

            return _boom

    broken_limiter = RedisRateLimiter(redis_client=_BrokenRedis())
    broken_spend = DailySpendGuard(redis_client=_BrokenRedis())
    app.dependency_overrides[get_rate_limiter] = lambda: broken_limiter
    app.dependency_overrides[get_spend_guard] = lambda: broken_spend

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_closed")
    resp_closed = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert resp_closed.status_code == 503
    assert resp_closed.headers["retry-after"] == "5"

    with pytest.raises(SpendUnavailableError):
        await broken_spend.reserve(
            project_id=TEST_PROJECT_ID,
            cap_usd=10.0,
            reserve_usd=0.01,
            settings=Settings(rate_limit_failure_policy="fail_closed"),
        )

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_open")
    resp_open = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert resp_open.status_code == 202

    res = await broken_spend.reserve(
        project_id=TEST_PROJECT_ID,
        cap_usd=10.0,
        reserve_usd=0.01,
        settings=Settings(rate_limit_failure_policy="fail_open"),
    )
    assert res.bypassed is True


async def test_unpriced_models_cannot_bypass_spend_protection(client, monkeypatch):
    await _seed_classified_run("run-unpriced-1", with_spec=False)
    await _seed_classified_run("run-unpriced-2", with_spec=False)
    await _seed_classified_run("run-unpriced-3", with_spec=False)

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "anthropic")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP", "2")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_UNPRICED_MODEL_POLICY", "cap_calls")

    async def fake_generate(run, db, settings):
        return AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="r",
            model="claude-sonnet-4-6",
            usage={"prompt_tokens": 500, "completion_tokens": 100},
        )

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", fake_generate)

    assert (await client.post("/v1/runs/run-unpriced-1/assertion-spec", headers=auth_headers())).status_code == 200
    assert (await client.post("/v1/runs/run-unpriced-2/assertion-spec", headers=auth_headers())).status_code == 200

    blocked = await client.post("/v1/runs/run-unpriced-3/assertion-spec", headers=auth_headers())
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_unpriced_calls(project_id=TEST_PROJECT_ID) == 2

    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_UNPRICED_MODEL_POLICY", "block")
    blocked_policy = await client.post("/v1/runs/run-unpriced-3/assertion-spec", headers=auth_headers())
    assert blocked_policy.status_code == 403

    monkeypatch.setenv("AGENTREPLAY_INGEST_MODEL_PRICES_JSON", '{"claude-sonnet-4-6": [3.0, 15.0]}')
    allowed_with_price = await client.post("/v1/runs/run-unpriced-3/assertion-spec", headers=auth_headers())
    assert allowed_with_price.status_code == 200


async def test_unpriced_pre_call_validation_error_releases_call_reservation(client, monkeypatch):
    await _seed_classified_run("run-unpriced-unclassified", with_spec=False)
    override = app.dependency_overrides[get_db]
    async for db in override():
        run = await db.get(Run, "run-unpriced-unclassified")
        run.classification_status = "none"
        await db.commit()

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "anthropic")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP", "1")

    r1 = await client.post("/v1/runs/run-unpriced-unclassified/assertion-spec", headers=auth_headers())
    assert r1.status_code == 409

    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_unpriced_calls(project_id=TEST_PROJECT_ID) == 0


async def test_cached_requests_bypass_llm_spend_but_respect_api_rate_limits(client, monkeypatch):
    await _seed_classified_run("run-cached-rl", with_spec=True)
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.0")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_RATE_LIMIT_PER_MIN", "2")
    monkeypatch.setenv("AGENTREPLAY_INGEST_API_IP_RATE_LIMIT_PER_MIN", "100")

    r1 = await client.post(
        "/v1/runs/run-cached-rl/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    r2 = await client.post(
        "/v1/runs/run-cached-rl/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    r3 = await client.post(
        "/v1/runs/run-cached-rl/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1


async def test_crossslot_error_does_not_fallback_to_non_atomic_sequential_writes(client, monkeypatch):
    calls = []

    class _CrossSlotRedis:
        def register_script(self, script_text: str):
            async def _script(*, keys, args):
                calls.append(list(keys))
                raise ResponseError("CROSSSLOT Keys in request don't hash to the same slot")

            return _script

    limiter = RedisRateLimiter(redis_client=_CrossSlotRedis())
    app.dependency_overrides[get_rate_limiter] = lambda: limiter

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_closed")
    r_closed = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert r_closed.status_code == 503
    assert r_closed.headers["retry-after"] == "5"
    assert len(calls) == 1
    assert len(calls[0]) == 2

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_open")
    r_open = await client.post("/v1/spans", json={"spans": [_span()]}, headers=auth_headers())
    assert r_open.status_code == 202
    assert len(calls) == 2


async def test_unreachable_redis_connection_failure_follows_policy(monkeypatch):
    bad_url = "redis://127.0.0.1:1/0"
    monkeypatch.setenv("AGENTREPLAY_INGEST_REDIS_URL", bad_url)
    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_REDIS_TIMEOUT_S", "0.2")

    app_closed = create_app(redis_url=bad_url)
    limiter = app_closed.state.rate_limiter

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_closed")
    with pytest.raises(Exception) as excinfo:
        await limiter.check("k", limit=5, window_seconds=60)
    assert excinfo.value.status_code == 503
    assert excinfo.value.headers["Retry-After"] == "5"

    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_open")
    await limiter.check("k", limit=5, window_seconds=60)
    await limiter.aclose()


async def test_unpriced_failed_provider_call_counts_against_daily_call_cap(client, monkeypatch):
    await _seed_classified_run("run-unpriced-fail-1", with_spec=False)
    await _seed_classified_run("run-unpriced-fail-2", with_spec=False)

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "anthropic")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP", "1")

    async def provider_boom(run, db, settings):
        raise RuntimeError("upstream anthropic 500")

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", provider_boom)

    with pytest.raises(RuntimeError, match="upstream anthropic 500"):
        await client.post("/v1/runs/run-unpriced-fail-1/assertion-spec", headers=auth_headers())

    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_unpriced_calls(project_id=TEST_PROJECT_ID) == 1

    blocked = await client.post("/v1/runs/run-unpriced-fail-2/assertion-spec", headers=auth_headers())
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    override = app.dependency_overrides[get_db]
    async for db in override():
        db.add(
            Run(
                id="run-cls-unpriced-cfg",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        await classify_run_async(
            "run-cls-unpriced-cfg",
            db,
            Settings(classifier_backend="sonnet", anthropic_api_key=None, llm_daily_unpriced_call_cap=1),
            spend_guard=guard,
        )
        assert await guard.get_daily_unpriced_calls(project_id=OTHER_PROJECT_ID) == 0

        db.add(
            Run(
                id="run-cls-unpriced-err",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        await classify_run_async(
            "run-cls-unpriced-err",
            db,
            Settings(classifier_backend="sonnet", anthropic_api_key="k", llm_daily_unpriced_call_cap=1),
            classify_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("upstream error")),
            spend_guard=guard,
        )
        assert await guard.get_daily_unpriced_calls(project_id=OTHER_PROJECT_ID) == 1


def test_sentinel_url_builds_sentinel_master_client(monkeypatch):
    from app import redis_client as redis_client_module

    captured = {}

    class _FakeSentinel:
        def __init__(self, sentinels, sentinel_kwargs=None, **kwargs):
            captured["sentinels"] = list(sentinels)
            captured["sentinel_kwargs"] = sentinel_kwargs
            captured["kwargs"] = kwargs

        def master_for(self, service_name, **kwargs):
            captured["service_name"] = service_name
            captured["master_kwargs"] = kwargs
            return "fake-master-client"

    monkeypatch.setattr(redis_client_module, "Sentinel", _FakeSentinel)

    client = _build_redis_client("redis+sentinel://:secret@s1:26379,s2:26380/mymaster/2", 1.5)
    assert client == "fake-master-client"
    assert captured["sentinels"] == [("s1", 26379), ("s2", 26380)]
    assert captured["service_name"] == "mymaster"
    assert captured["kwargs"]["password"] == "secret"
    assert captured["kwargs"]["db"] == 2
    assert captured["kwargs"]["socket_timeout"] == 1.5

    with pytest.raises(ValueError, match="sentinel host"):
        _build_redis_client("sentinel:///mymaster/0", 1.0)


async def test_priced_provider_call_with_missing_usage_retains_reservation_instead_of_refunding(
    client, monkeypatch
):
    await _seed_classified_run("run-missing-usage-1", with_spec=False)
    await _seed_classified_run("run-missing-usage-2", with_spec=False)

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "test-meta-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")

    import openai

    class _FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(
                            content=None,
                            tool_calls=[
                                SimpleNamespace(
                                    function=SimpleNamespace(
                                        name="generate_assertion_spec",
                                        arguments=json.dumps(
                                            {
                                                "must_call_tools": ["search"],
                                                "must_not_call_tools": [],
                                                "max_steps": 3,
                                                "no_exception": True,
                                                "semantic_rubric": None,
                                                "rationale": "r",
                                            }
                                        ),
                                    )
                                )
                            ],
                        ),
                    )
                ],
                usage=None,
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)

    resp1 = await client.post("/v1/runs/run-missing-usage-1/assertion-spec", headers=auth_headers())
    assert resp1.status_code == 200
    assert resp1.json().get("usage") is None

    guard = app.dependency_overrides[get_spend_guard]()
    spent_after_http = await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID)
    assert spent_after_http >= 0.017

    resp2 = await client.post("/v1/runs/run-missing-usage-2/assertion-spec", headers=auth_headers())
    assert resp2.status_code == 429

    override = app.dependency_overrides[get_db]
    async for db in override():
        db.add(
            Run(
                id="run-cls-missing-usage",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        await classify_run_async(
            "run-cls-missing-usage",
            db,
            Settings(classifier_backend="meta", meta_api_key="k", llm_daily_spend_cap_usd=0.05),
            classify_fn=lambda *a: ClassificationResult(
                failure_class="other",
                culprit_span_id=None,
                diagnosis="ok",
                suggested_assertion=None,
                model="muse-spark-1.3",
                backend="meta",
                usage=None,
            ),
            spend_guard=guard,
        )
        spent_cls = await guard.get_daily_spend_usd(project_id=OTHER_PROJECT_ID)
        assert spent_cls >= 0.017


async def test_anthropic_and_nim_parse_exceptions_preserve_usage_and_settle_actual_cost(
    client, monkeypatch
):
    import anthropic
    import openai

    class _BadAnthropicMessages:
        def create(self, **kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="no tool call here")],
                usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            )

    class _BadAnthropicClient:
        def __init__(self, api_key):
            self.messages = _BadAnthropicMessages()

    class _BadNimCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            tool_calls=[
                                SimpleNamespace(
                                    function=SimpleNamespace(arguments="{not-valid-json")
                                )
                            ]
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=200),
            )

    class _BadNimClient:
        def __init__(self, api_key, base_url):
            self.chat = SimpleNamespace(completions=_BadNimCompletions())

    monkeypatch.setattr(anthropic, "Anthropic", _BadAnthropicClient)
    monkeypatch.setattr(openai, "OpenAI", _BadNimClient)

    with pytest.raises(ProviderResponseError) as exc_cls_ant:
        classify_with_anthropic("trace", api_key="k", model="claude-sonnet-4-6")
    assert exc_cls_ant.value.usage == {"prompt_tokens": 1000, "completion_tokens": 200}

    with pytest.raises(ProviderResponseError) as exc_cls_nim:
        classify_with_nim("trace", api_key="k", model="meta/llama-3.1-70b-instruct", base_url="http://x")
    assert exc_cls_nim.value.usage == {"prompt_tokens": 1000, "completion_tokens": 200}

    with pytest.raises(ProviderResponseError) as exc_spec_ant:
        generate_with_anthropic("t", "d", None, api_key="k", model="claude-sonnet-4-6")
    assert exc_spec_ant.value.usage == {"prompt_tokens": 1000, "completion_tokens": 200}

    with pytest.raises(ProviderResponseError) as exc_spec_nim:
        generate_with_nim("t", "d", None, api_key="k", model="meta/llama-3.1-70b-instruct", base_url="http://x")
    assert exc_spec_nim.value.usage == {"prompt_tokens": 1000, "completion_tokens": 200}

    prices_json = json.dumps(
        {
            "claude-sonnet-4-6": [3.0, 15.0],
            "meta/llama-3.1-70b-instruct": [1.0, 2.0],
        }
    )
    guard = app.dependency_overrides[get_spend_guard]()
    override = app.dependency_overrides[get_db]
    async for db in override():
        db.add(
            Run(
                id="run-ant-parse-err",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        cls_settings = Settings(
            classifier_backend="sonnet",
            anthropic_api_key="k",
            anthropic_model="claude-sonnet-4-6",
            model_prices_json=prices_json,
            llm_daily_spend_cap_usd=1.0,
        )
        await classify_run_async("run-ant-parse-err", db, cls_settings, spend_guard=guard)
        run_row = await db.get(Run, "run-ant-parse-err")
        assert run_row.classification_status == "error"
        assert run_row.diagnosis["usage"] == {"prompt_tokens": 1000, "completion_tokens": 200}
        assert await guard.get_daily_spend_usd(project_id=OTHER_PROJECT_ID, settings=cls_settings) == pytest.approx(
            0.006
        )

    await _seed_classified_run("run-nim-parse-err", with_spec=False)
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "nim")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_NIM_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_NIM_MODEL", "meta/llama-3.1-70b-instruct")
    monkeypatch.setenv("AGENTREPLAY_INGEST_MODEL_PRICES_JSON", prices_json)
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "1.0")

    with pytest.raises(ProviderResponseError):
        await client.post("/v1/runs/run-nim-parse-err/assertion-spec", headers=auth_headers())

    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.0014)


async def test_provider_failures_without_usage_retain_reservation_while_precall_releases(
    client, monkeypatch
):
    await _seed_classified_run("run-err-nousage", with_spec=False)
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "1.0")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")

    bad_ep = await client.post(
        "/v1/runs/run-err-nousage/generate-test",
        json={"entrypoint": "not-valid-entrypoint"},
        headers=auth_headers(),
    )
    assert bad_ep.status_code == 400
    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == 0.0

    async def err_no_usage(run, db, settings):
        raise meta_module.MetaResponseError("empty choices", usage=None)

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", err_no_usage)
    with pytest.raises(meta_module.MetaResponseError):
        await client.post("/v1/runs/run-err-nousage/assertion-spec", headers=auth_headers())

    spent_http = await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID)
    assert spent_http >= 0.017

    override = app.dependency_overrides[get_db]
    async for db in override():
        db.add(
            Run(
                id="run-cls-precall-cfg",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        db.add(
            Run(
                id="run-cls-fail-nousage",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()

        await classify_run_async(
            "run-cls-precall-cfg",
            db,
            Settings(classifier_backend="meta", meta_api_key=None, llm_daily_spend_cap_usd=1.0),
            spend_guard=guard,
        )
        assert await guard.get_daily_spend_usd(project_id=OTHER_PROJECT_ID) == 0.0

        await classify_run_async(
            "run-cls-fail-nousage",
            db,
            Settings(classifier_backend="meta", meta_api_key="k", llm_daily_spend_cap_usd=1.0),
            classify_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("upstream 500")),
            spend_guard=guard,
        )
        assert await guard.get_daily_spend_usd(project_id=OTHER_PROJECT_ID) >= 0.017


async def test_reservation_uses_actual_max_tokens_and_includes_system_prompt(client, monkeypatch):
    sonnet_settings = Settings(classifier_backend="sonnet", assertion_spec_backend="sonnet")
    meta_settings = Settings(classifier_backend="meta", assertion_spec_backend="meta")
    assert classifier_max_tokens_for(sonnet_settings) == 1024
    assert classifier_max_tokens_for(meta_settings) == meta_module.DEFAULT_MAX_TOKENS
    assert assertion_spec_max_tokens_for(sonnet_settings) == 1024
    assert assertion_spec_max_tokens_for(meta_settings) == meta_module.DEFAULT_MAX_TOKENS

    await _seed_classified_run("run-size-check", with_spec=False)
    override = app.dependency_overrides[get_db]
    async for db in override():
        from app import crud

        run = await crud.get_run_with_spans(db, project_id=TEST_PROJECT_ID, run_id="run-size-check")
        summary = classifier_module.build_trace_summary(run, run.spans)
        cls_chars = classifier_prompt_chars(run)
        spec_chars = assertion_spec_prompt_chars(run)
        assert cls_chars > len(summary) + len(classifier_module._system_prompt())
        assert spec_chars > len(summary) + len(assertion_spec_module._system_prompt())

    prices_json = json.dumps({"claude-sonnet-4-6": [3.0, 15.0]})
    tiny_config_reserve = reservation_amount_usd(
        len(summary),
        "claude-sonnet-4-6",
        reserve_output_tokens=1,
        extra_prices=parse_extra_prices(prices_json),
    )
    actual_spec_reserve = reservation_amount_usd(
        spec_chars,
        "claude-sonnet-4-6",
        reserve_output_tokens=1024,
        extra_prices=parse_extra_prices(prices_json),
    )
    assert actual_spec_reserve > 0.015 > tiny_config_reserve

    cap_between = round((tiny_config_reserve + actual_spec_reserve) / 2, 6)
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "sonnet")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_MODEL", "claude-sonnet-4-6")
    monkeypatch.setenv("AGENTREPLAY_INGEST_MODEL_PRICES_JSON", prices_json)
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_SPEND_RESERVE_OUTPUT_TOKENS", "1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", str(cap_between))

    blocked = await client.post("/v1/runs/run-size-check/assertion-spec", headers=auth_headers())
    assert blocked.status_code == 429

    actual_cls_reserve = reservation_amount_usd(
        cls_chars,
        "claude-sonnet-4-6",
        reserve_output_tokens=1024,
        extra_prices=parse_extra_prices(prices_json),
    )
    cap_cls_between = round((tiny_config_reserve + actual_cls_reserve) / 2, 6)
    guard = app.dependency_overrides[get_spend_guard]()
    async for db in override():
        db.add(
            Run(
                id="run-cls-size-check",
                project_id=OTHER_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        await classify_run_async(
            "run-cls-size-check",
            db,
            Settings(
                classifier_backend="sonnet",
                anthropic_api_key="k",
                anthropic_model="claude-sonnet-4-6",
                model_prices_json=prices_json,
                llm_spend_reserve_output_tokens=1,
                llm_daily_spend_cap_usd=cap_cls_between,
            ),
            classify_fn=lambda *a: pytest.fail("should block under real max_tokens + system prompt reserve"),
            spend_guard=guard,
        )
        run_cls = await db.get(Run, "run-cls-size-check")
        assert run_cls.classification_status == "error"
        assert "spend cap" in run_cls.diagnosis["error"].lower()


async def test_cancellation_during_provider_call_retains_reservation_without_double_settle(
    client, monkeypatch
):
    guard = app.dependency_overrides[get_spend_guard]()
    override = app.dependency_overrides[get_db]
    started = threading.Event()
    release = threading.Event()

    def slow_blocking_classify(trace_summary, settings):
        started.set()
        release.wait(timeout=5.0)
        return ClassificationResult(
            failure_class="other",
            culprit_span_id=None,
            diagnosis="done",
            suggested_assertion=None,
            model="muse-spark-1.3",
            backend="meta",
            usage={"prompt_tokens": 100, "completion_tokens": 50, "cost_usd": 0.0003},
        )

    async for db in override():
        db.add(
            Run(
                id="run-cancel-cls",
                project_id=TEST_PROJECT_ID,
                started_at=datetime.now(timezone.utc),
                last_seen_at=datetime.now(timezone.utc),
                status="failure",
                classification_status="none",
            )
        )
        await db.commit()
        task = asyncio.create_task(
            classify_run_async(
                "run-cancel-cls",
                db,
                Settings(classifier_backend="meta", meta_api_key="k", llm_daily_spend_cap_usd=1.0),
                classify_fn=slow_blocking_classify,
                spend_guard=guard,
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    release.set()
    await asyncio.sleep(0.05)

    retained_cls = await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID)
    assert retained_cls >= 0.017

    await _seed_classified_run("run-cancel-spec", with_spec=False)
    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "k")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "1.0")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")

    http_started = asyncio.Event()
    http_release = asyncio.Event()

    async def slow_spec(run, db, settings):
        http_started.set()
        await http_release.wait()
        raise AssertionError("unreached")

    monkeypatch.setattr(runs_router, "generate_assertion_spec_for_run", slow_spec)
    http_task = asyncio.create_task(
        client.post("/v1/runs/run-cancel-spec/assertion-spec", headers=auth_headers())
    )
    await http_started.wait()
    http_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await http_task
    http_release.set()

    spent_after_http_cancel = await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID)
    assert spent_after_http_cancel >= retained_cls + 0.017


async def test_utc_midnight_rollover_resets_spend_and_settles_inflight_against_original_day(
    client,
):
    guard = app.dependency_overrides[get_spend_guard]()
    fake_redis = guard._pool._explicit_client
    before_midnight_ms = int(datetime(2026, 1, 15, 23, 59, 55, tzinfo=timezone.utc).timestamp() * 1000)
    after_midnight_ms = int(datetime(2026, 1, 16, 0, 0, 5, tzinfo=timezone.utc).timestamp() * 1000)
    fake_redis._now_ms_override = before_midnight_ms

    day_n_res = await guard.reserve(
        project_id=TEST_PROJECT_ID,
        cap_usd=0.03,
        reserve_usd=0.02,
        is_unpriced=False,
        unpriced_call_cap=20,
        model="muse-spark-1.3",
    )
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.02)

    with pytest.raises(SpendExceededError) as exc_info:
        await guard.reserve(
            project_id=TEST_PROJECT_ID,
            cap_usd=0.03,
            reserve_usd=0.02,
            is_unpriced=False,
            unpriced_call_cap=20,
            model="muse-spark-1.3",
        )
    assert 1 <= exc_info.value.retry_after_seconds <= 10

    fake_redis._now_ms_override = after_midnight_ms
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == 0.0

    day_n_plus_1_res = await guard.reserve(
        project_id=TEST_PROJECT_ID,
        cap_usd=0.03,
        reserve_usd=0.02,
        is_unpriced=False,
        unpriced_call_cap=20,
        model="muse-spark-1.3",
    )
    assert day_n_plus_1_res.day_index == day_n_res.day_index + 1

    await guard.settle(day_n_res, 0.0021, provider_called=True)
    await guard.settle(day_n_res, 0.0, provider_called=False)

    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.02)

    fake_redis._now_ms_override = before_midnight_ms
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) == pytest.approx(0.0021)


async def test_regression_cases_endpoint_enforces_spend_cap_and_missing_usage_accounting(
    client, monkeypatch
):
    await _seed_classified_run("run-reg-1", with_spec=False)
    await _seed_classified_run("run-reg-2", with_spec=False)
    await _seed_classified_run("run-reg-cached", with_spec=True)

    monkeypatch.setenv("AGENTREPLAY_INGEST_ASSERTION_SPEC_BACKEND", "meta")
    monkeypatch.setenv("AGENTREPLAY_INGEST_META_API_KEY", "test-meta-key")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD", "0.03")
    monkeypatch.setenv("AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR", "100")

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

    created = await client.post(
        "/v1/regression-cases",
        json={"run_id": "run-reg-1", "entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert created.status_code == 201

    guard = app.dependency_overrides[get_spend_guard]()
    assert await guard.get_daily_spend_usd(project_id=TEST_PROJECT_ID) >= 0.017

    blocked = await client.post(
        "/v1/regression-cases",
        json={"run_id": "run-reg-2", "entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1

    cached = await client.post(
        "/v1/regression-cases",
        json={"run_id": "run-reg-cached", "entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert cached.status_code == 201
