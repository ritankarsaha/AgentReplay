from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx
from sqlalchemy import select

import app.billing as billing_mod
from app.assertion_spec import AssertionSpec
from app.classifier import ClassificationResult, classify_run_async
from app.config import get_settings
from app.db import get_db
from app.main import app
from app.models import ProjectMonthlyUsage, Run

from .conftest import (
    OWNER_EMAIL,
    TEST_PROJECT_ID,
    auth_headers,
    viewer_headers,
)
from .test_spans import _span


def _stripe_signature(payload: bytes, secret: str, *, ts: int | None = None) -> str:
    timestamp = int(time.time()) if ts is None else ts
    signed = f"{timestamp}.".encode("utf-8") + payload
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


# --- Self-hosted isolation guarantees ---------------------------------------


async def test_self_hosted_never_meters_or_enforces_quotas(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "false")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MONTHLY_SPANS", "2")

    # Send more than 2 spans -- self-hosted must accept all without metering.
    spans = [_span(run_id="r-sh", span_id=f"s-{i}") for i in range(5)]
    resp = await client.post("/v1/spans", json={"spans": spans}, headers=auth_headers())
    assert resp.status_code == 202
    assert resp.json() == {"accepted": 5}
    assert "x-agentreplay-quota-warning" not in {k.lower() for k in resp.headers}

    # No project_monthly_usage row should exist.
    override = app.dependency_overrides[get_db]
    async for db in override():
        rows = list(await db.scalars(select(ProjectMonthlyUsage)))
        assert rows == []

    summary = await client.get("/v1/usage/summary", headers=auth_headers())
    assert summary.status_code == 200
    body = summary.json()
    assert body["deployment_mode"] == "self_hosted"
    assert body["metered"] is False
    assert body["plan"] == "self_hosted"
    assert body["spans"]["limit"] is None

    plans = await client.get("/v1/billing/plans")
    assert plans.status_code == 200
    assert plans.json()["hosted"] is False

    account = await client.get("/v1/billing/account", headers=viewer_headers())
    assert account.status_code == 200
    assert account.json()["hosted"] is False
    assert account.json()["portal_available"] is False

    # Billing write/webhook endpoints are disabled in self-hosted mode.
    assert (
        await client.post("/v1/billing/checkout", json={"plan": "pro"}, headers=viewer_headers())
    ).status_code == 404
    assert (
        await client.post("/v1/billing/portal", json={}, headers=viewer_headers())
    ).status_code == 404
    assert (
        await client.post("/v1/billing/sync", headers=viewer_headers())
    ).status_code == 404
    assert (
        await client.post("/v1/billing/webhook", content=b"{}")
    ).status_code == 404


# --- Hosted mode: free tier quotas, soft warning, hard enforcement ----------


async def test_hosted_free_tier_project_and_seat_limits(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "true")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MAX_PROJECTS", "1")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MAX_SEATS", "1")

    # OWNER_EMAIL already owns TEST_PROJECT_ID (1 project); creating a 2nd fails with 402.
    resp = await client.post(
        "/v1/account/projects",
        json={"name": "Second Agent"},
        headers=viewer_headers(OWNER_EMAIL),
    )
    assert resp.status_code == 402
    body = resp.json()
    assert body["code"] == "quota_exceeded"
    assert body["metric"] == "projects"
    assert body["plan"] == "free"
    assert "/billing" in body["upgrade_url"]

    # Free tier allows only 1 seat (owner). Adding a member fails with 402.
    seat_resp = await client.put(
        f"/v1/account/projects/{TEST_PROJECT_ID}/members",
        json={"email": "teammate@example.com", "role": "viewer"},
        headers=viewer_headers(OWNER_EMAIL),
    )
    assert seat_resp.status_code == 402
    assert seat_resp.json()["metric"] == "seats"


async def test_hosted_span_metering_soft_warning_and_hard_enforcement(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "true")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MONTHLY_SPANS", "5")
    monkeypatch.setenv("AGENTREPLAY_INGEST_SOFT_WARNING_RATIO", "0.8")

    # 1. Ingest 3 spans (60% -> no soft warning yet).
    r1 = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r1", span_id=f"s-{i}", type_="llm") for i in range(3)]},
        headers=auth_headers(),
    )
    assert r1.status_code == 202
    assert r1.json() == {"accepted": 3}
    assert r1.headers["x-agentreplay-quota-used"] == "3"
    assert r1.headers["x-agentreplay-quota-limit"] == "5"
    assert "x-agentreplay-quota-warning" not in {k.lower() for k in r1.headers}

    # 2. Idempotent retry of the exact same spans must NOT increase the meter.
    r1_dup = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r1", span_id=f"s-{i}", type_="llm") for i in range(3)]},
        headers=auth_headers(),
    )
    assert r1_dup.status_code == 202
    assert r1_dup.headers["x-agentreplay-quota-used"] == "3"

    # 3. Ingest 1 more span -> 4 / 5 (80% -> soft warning header!).
    r2 = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r1", span_id="s-3", type_="tool")]},
        headers=auth_headers(),
    )
    assert r2.status_code == 202
    assert r2.headers["x-agentreplay-quota-used"] == "4"
    assert r2.headers["x-agentreplay-quota-remaining"] == "1"
    assert "Approaching monthly spans limit" in r2.headers["x-agentreplay-quota-warning"]

    # 4. Attempt to ingest 2 new spans (4 + 2 = 6 > 5) -> hard enforcement (402), no partial insert!
    r3 = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r1", span_id="s-4"), _span(run_id="r1", span_id="s-5")]},
        headers=auth_headers(),
    )
    assert r3.status_code == 402
    err = r3.json()
    assert err["code"] == "quota_exceeded"
    assert err["metric"] == "spans"
    assert err["used"] == 4
    assert err["limit"] == 5

    # Verify s-4 and s-5 were NOT persisted, and retry of already-persisted s-3 still succeeds.
    r_retry = await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r1", span_id="s-3", type_="tool")]},
        headers=auth_headers(),
    )
    assert r_retry.status_code == 202

    summary = (await client.get("/v1/usage/summary", headers=auth_headers())).json()
    assert summary["spans"]["used"] == 4
    assert summary["llm_spans"] == 3
    assert summary["soft_warning"] is not None


# --- Hosted LLM call metering & Issue #39 reservation check -----------------


async def test_assertion_spec_quota_only_consumed_when_model_runs(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "true")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MONTHLY_LLM_CALLS", "1")
    monkeypatch.delenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", raising=False)

    await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="run-q", span_id="sq-1")]},
        headers=auth_headers(),
    )

    # Unclassified run -> 409, must NOT consume monthly LLM quota.
    assert (
        await client.post("/v1/runs/run-q/assertion-spec", headers=auth_headers())
    ).status_code == 409

    # Mark run classified, but leave Anthropic key unset -> 503, must NOT consume quota.
    override = app.dependency_overrides[get_db]
    async for db in override():
        run = await db.get(Run, "run-q")
        run.status = "failure"
        run.classification_status = "done"
        run.failure_class = "tool_execution_error"
        run.diagnosis = {"text": "tool failed"}
        await db.commit()

    assert (
        await client.post("/v1/runs/run-q/assertion-spec", headers=auth_headers())
    ).status_code == 503

    summary_before = (await client.get("/v1/usage/summary", headers=auth_headers())).json()
    assert summary_before["llm_calls"]["used"] == 0

    # Now configure a key and stub generate_assertion_spec -> consumes 1 LLM call.
    monkeypatch.setenv("AGENTREPLAY_INGEST_ANTHROPIC_API_KEY", "sk-test")
    import app.assertion_spec as as_mod

    monkeypatch.setattr(
        as_mod,
        "generate_assertion_spec",
        lambda *a, **kw: AssertionSpec(
            must_call_tools=["search"],
            must_not_call_tools=[],
            max_steps=None,
            no_exception=True,
            rationale="ok",
            model="test-model",
        ),
    )

    ok = await client.post("/v1/runs/run-q/assertion-spec", headers=auth_headers())
    assert ok.status_code == 200

    # Generating test files now reuses existing diagnosis.assertion_spec -> NO 2nd LLM call!
    gen = await client.post(
        "/v1/runs/run-q/generate-test",
        json={"entrypoint": "mod.path:fn"},
        headers=auth_headers(),
    )
    assert gen.status_code == 200

    # A 2nd fresh assertion-spec call hits the 1-call monthly cap -> 402!
    blocked = await client.post("/v1/runs/run-q/assertion-spec", headers=auth_headers())
    assert blocked.status_code == 402
    assert blocked.json()["metric"] == "llm_calls"


async def test_background_classifier_respects_hosted_llm_quota(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "true")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MONTHLY_LLM_CALLS", "0")

    await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="run-bg", span_id="sbg-1")]},
        headers=auth_headers(),
    )

    override = app.dependency_overrides[get_db]
    async for db in override():
        run = await db.get(Run, "run-bg")
        run.status = "failure"
        await db.commit()

        called = False

        def fake_classify(*args, **kwargs):
            nonlocal called
            called = True
            return ClassificationResult("x", None, "d", {}, "m", "sonnet")

        await classify_run_async("run-bg", db, get_settings(), classify_fn=fake_classify)
        assert called is False
        await db.refresh(run)
        assert run.classification_status == "error"
        assert run.diagnosis["quota_exceeded"] is True


# --- Stripe checkout, webhook, portal, seats, and usage reconciliation ------


async def test_stripe_checkout_webhook_portal_seats_and_usage_sync(client, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_HOSTED", "true")
    monkeypatch.setenv("AGENTREPLAY_INGEST_FREE_PLAN_MONTHLY_SPANS", "5")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_WEBHOOK_SECRET", "whsec_test_123")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_PRICE_PRO_SEAT", "price_pro_seat")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_PRICE_PRO_USAGE", "price_pro_usage")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_METER_EVENT_NAME", "agentreplay_spans")
    monkeypatch.setenv("AGENTREPLAY_INGEST_STRIPE_METER_MODE", "total")

    stripe_calls: list[tuple[str, str]] = []

    def stripe_handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        stripe_calls.append((request.url.path, body))
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": "cus_123"})
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(
                200, json={"id": "cs_123", "url": "https://checkout.stripe.test/cs_123"}
            )
        if request.url.path == "/v1/billing_portal/sessions":
            return httpx.Response(
                200, json={"id": "bps_123", "url": "https://billing.stripe.test/bps_123"}
            )
        if request.url.path.startswith("/v1/subscription_items/si_seat"):
            return httpx.Response(200, json={"id": "si_seat_1"})
        if request.url.path == "/v1/billing/meter_events":
            return httpx.Response(200, json={"identifier": "ok"})
        return httpx.Response(404, json={"error": "not mocked"})

    transport = httpx.MockTransport(stripe_handler)
    monkeypatch.setattr(
        billing_mod,
        "build_stripe_provider",
        lambda s: billing_mod.StripeBillingProvider(
            secret_key=s.stripe_secret_key, transport=transport
        ),
    )
    import app.routers.billing as billing_router
    import app.routers.account as account_router

    monkeypatch.setattr(billing_router, "build_stripe_provider", billing_mod.build_stripe_provider)
    monkeypatch.setattr(account_router, "build_stripe_provider", billing_mod.build_stripe_provider)

    # 1. Start Checkout Session.
    checkout = await client.post(
        "/v1/billing/checkout",
        json={"plan": "pro"},
        headers=viewer_headers(OWNER_EMAIL),
    )
    assert checkout.status_code == 200
    assert checkout.json() == {
        "session_id": "cs_123",
        "url": "https://checkout.stripe.test/cs_123",
    }

    # 2. Invalid webhook signature is rejected with 400.
    bad_hook = await client.post(
        "/v1/billing/webhook",
        content=b"{}",
        headers={"Stripe-Signature": "t=1,v1=bad"},
    )
    assert bad_hook.status_code == 400

    # 3. Valid subscription.created webhook upgrades account to Pro.
    sub_event = {
        "id": "evt_sub_1",
        "type": "customer.subscription.created",
        "data": {
            "object": {
                "id": "sub_123",
                "customer": "cus_123",
                "status": "active",
                "current_period_start": 1764547200,
                "current_period_end": 1767225600,
                "cancel_at_period_end": False,
                "metadata": {"owner_email": OWNER_EMAIL, "plan": "pro"},
                "items": {
                    "data": [
                        {
                            "id": "si_seat_1",
                            "quantity": 1,
                            "price": {"id": "price_pro_seat", "recurring": {"usage_type": "licensed"}},
                        },
                        {
                            "id": "si_usage_1",
                            "price": {"id": "price_pro_usage", "recurring": {"usage_type": "metered"}},
                        },
                    ]
                },
            }
        },
    }
    raw_event = json.dumps(sub_event).encode("utf-8")
    sig = _stripe_signature(raw_event, "whsec_test_123")
    hook_ok = await client.post(
        "/v1/billing/webhook", content=raw_event, headers={"Stripe-Signature": sig}
    )
    assert hook_ok.status_code == 200
    assert hook_ok.json()["processed"] is True

    # Duplicate webhook event is idempotent no-op.
    hook_dup = await client.post(
        "/v1/billing/webhook", content=raw_event, headers={"Stripe-Signature": sig}
    )
    assert hook_dup.status_code == 200
    assert hook_dup.json()["duplicate"] is True

    # 4. Account now allows creating a 2nd project and adding a seat (syncing seat_count=2 to Stripe).
    p2 = await client.post(
        "/v1/account/projects",
        json={"name": "Second Pro Agent"},
        headers=viewer_headers(OWNER_EMAIL),
    )
    assert p2.status_code == 201

    seat_add = await client.put(
        f"/v1/account/projects/{TEST_PROJECT_ID}/members",
        json={"email": "teammate@example.com", "role": "admin"},
        headers=viewer_headers(OWNER_EMAIL),
    )
    assert seat_add.status_code == 200
    assert any(
        path == "/v1/subscription_items/si_seat_1" and "quantity=2" in body
        for path, body in stripe_calls
    )

    # 5. Customer portal session returns URL.
    portal = await client.post(
        "/v1/billing/portal", json={}, headers=viewer_headers(OWNER_EMAIL)
    )
    assert portal.status_code == 200
    assert portal.json()["url"] == "https://billing.stripe.test/bps_123"

    # 6. Ingest spans and reconcile metered usage to Stripe; second sync sends 0 delta.
    await client.post(
        "/v1/spans",
        json={"spans": [_span(run_id="r-pro", span_id=f"sp-{i}") for i in range(4)]},
        headers=auth_headers(),
    )
    sync1 = await client.post("/v1/billing/sync", headers=viewer_headers(OWNER_EMAIL))
    assert sync1.status_code == 200
    assert sync1.json()["synced_spans"] == 4

    sync2 = await client.post("/v1/billing/sync", headers=viewer_headers(OWNER_EMAIL))
    assert sync2.status_code == 200
    assert sync2.json()["synced_spans"] == 0

    acct = (await client.get("/v1/billing/account", headers=viewer_headers(OWNER_EMAIL))).json()
    assert acct["plan"] == "pro"
    assert acct["seat_count"] == 2
    assert acct["project_count"] == 2
    row = next(r for r in acct["projects_usage"] if r["project_id"] == TEST_PROJECT_ID)
    assert row["span_count"] == 4
    assert row["billed_span_count"] == 4

    # 7. Subscription deletion downgrades back to Free quotas.
    del_event = {
        "id": "evt_sub_del",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_123", "customer": "cus_123"}},
    }
    raw_del = json.dumps(del_event).encode("utf-8")
    sig_del = _stripe_signature(raw_del, "whsec_test_123")
    assert (
        await client.post(
            "/v1/billing/webhook", content=raw_del, headers={"Stripe-Signature": sig_del}
        )
    ).status_code == 200

    acct_after = (
        await client.get("/v1/billing/account", headers=viewer_headers(OWNER_EMAIL))
    ).json()
    assert acct_after["plan"] == "free"
    assert acct_after["status"] == "canceled"
