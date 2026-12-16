"""Stripe billing integration, webhook verification, and usage reconciliation.

All external calls happen ONLY when `settings.is_hosted` is True and a Stripe
secret key is configured. Self-hosted deployments never initialize or invoke
this provider.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .metering import (
    billable_llm_target,
    billable_span_target,
    count_account_seats,
    current_period_month,
    get_or_create_billing_account,
    get_usage_row,
)
from .models import BillingAccount, BillingEvent, Project
from .plans import PAID_PLAN_IDS, resolve_effective_plan


class BillingDisabledError(Exception):
    """Raised when billing endpoints are invoked on a self-hosted deployment."""


class BillingNotConfiguredError(Exception):
    """Raised when Stripe credentials/prices are missing in hosted mode."""


class BillingProviderError(Exception):
    """Raised when Stripe returns a 4xx/5xx or transport error."""


class WebhookSignatureError(Exception):
    """Raised when a Stripe webhook signature is missing, malformed, or invalid."""


def _insert(session: AsyncSession, table):
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        return pg_insert(table)
    return sqlite_insert(table)


def _form_encode(data: Dict[str, Any]) -> Dict[str, str]:
    encoded: Dict[str, str] = {}
    for k, v in data.items():
        if v is None:
            continue
        if isinstance(v, bool):
            encoded[k] = "true" if v else "false"
        else:
            encoded[k] = str(v)
    return encoded


class StripeBillingProvider:
    """Minimal, testable Stripe REST API client over `httpx.AsyncClient`."""

    def __init__(
        self,
        *,
        secret_key: str,
        api_base: str = "https://api.stripe.com",
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = 15.0,
    ) -> None:
        self.secret_key = secret_key
        self.api_base = api_base.rstrip("/")
        self._transport = transport
        self._timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.api_base,
            timeout=self._timeout,
            transport=self._transport,
            headers={"Authorization": f"Bearer {self.secret_key}"},
        )

    async def _post(
        self,
        path: str,
        payload: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        headers = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        async with self._client() as client:
            try:
                resp = await client.post(path, data=_form_encode(payload), headers=headers)
            except httpx.HTTPError as exc:
                raise BillingProviderError(f"Stripe request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise BillingProviderError(
                f"Stripe {path} returned {resp.status_code}: {resp.text[:300]}"
            )
        return resp.json()

    async def create_customer(self, *, email: str) -> str:
        body = await self._post(
            "/v1/customers",
            {"email": email, "metadata[owner_email]": email},
            idempotency_key=f"customer:{email}",
        )
        return body["id"]

    async def create_checkout_session(
        self,
        *,
        customer_id: str,
        owner_email: str,
        plan: str,
        seat_price_id: str,
        usage_price_id: Optional[str],
        seat_count: int,
        success_url: str,
        cancel_url: str,
    ) -> Tuple[str, str]:
        payload: Dict[str, Any] = {
            "mode": "subscription",
            "customer": customer_id,
            "client_reference_id": owner_email,
            "success_url": success_url,
            "cancel_url": cancel_url,
            "line_items[0][price]": seat_price_id,
            "line_items[0][quantity]": max(1, seat_count),
            "metadata[owner_email]": owner_email,
            "metadata[plan]": plan,
            "subscription_data[metadata][owner_email]": owner_email,
            "subscription_data[metadata][plan]": plan,
        }
        if usage_price_id:
            payload["line_items[1][price]"] = usage_price_id
        body = await self._post("/v1/checkout/sessions", payload)
        return body["id"], body["url"]

    async def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        body = await self._post(
            "/v1/billing_portal/sessions",
            {"customer": customer_id, "return_url": return_url},
        )
        return body["url"]

    async def update_seat_quantity(self, *, subscription_item_id: str, quantity: int) -> None:
        await self._post(
            f"/v1/subscription_items/{subscription_item_id}",
            {"quantity": max(1, quantity), "proration_behavior": "create_prorations"},
        )

    async def report_meter_event(
        self,
        *,
        event_name: str,
        customer_id: str,
        value: int,
        identifier: str,
        timestamp: Optional[datetime] = None,
    ) -> None:
        ts = int((timestamp or datetime.now(timezone.utc)).timestamp())
        await self._post(
            "/v1/billing/meter_events",
            {
                "event_name": event_name,
                "identifier": identifier,
                "timestamp": ts,
                "payload[stripe_customer_id]": customer_id,
                "payload[value]": value,
            },
            idempotency_key=identifier,
        )

    async def report_subscription_usage_record(
        self,
        *,
        subscription_item_id: str,
        quantity: int,
        identifier: str,
        timestamp: Optional[datetime] = None,
    ) -> None:
        ts = int((timestamp or datetime.now(timezone.utc)).timestamp())
        await self._post(
            f"/v1/subscription_items/{subscription_item_id}/usage_records",
            {"quantity": quantity, "timestamp": ts, "action": "increment"},
            idempotency_key=identifier,
        )


def build_stripe_provider(
    settings: Settings, *, transport: Optional[httpx.AsyncBaseTransport] = None
) -> StripeBillingProvider:
    if not settings.is_hosted:
        raise BillingDisabledError("Billing is disabled on self-hosted deployments")
    if not settings.stripe_secret_key:
        raise BillingNotConfiguredError("AGENTREPLAY_INGEST_STRIPE_SECRET_KEY is not set")
    return StripeBillingProvider(
        secret_key=settings.stripe_secret_key,
        api_base=settings.stripe_api_base,
        transport=transport,
    )


def verify_stripe_signature(
    payload: bytes,
    sig_header: Optional[str],
    secret: Optional[str],
    *,
    tolerance_seconds: int = 300,
    now: Optional[int] = None,
) -> None:
    if not secret:
        raise WebhookSignatureError("Webhook secret is not configured")
    if not sig_header:
        raise WebhookSignatureError("Missing Stripe-Signature header")

    timestamp: Optional[int] = None
    signatures: list[str] = []
    for part in sig_header.split(","):
        key, sep, val = part.strip().partition("=")
        if not sep:
            continue
        if key == "t" and val.isdigit():
            timestamp = int(val)
        elif key == "v1" and val:
            signatures.append(val)

    if timestamp is None or not signatures:
        raise WebhookSignatureError("Malformed Stripe-Signature header")

    current_ts = int(time.time()) if now is None else now
    if abs(current_ts - timestamp) > tolerance_seconds:
        raise WebhookSignatureError("Webhook timestamp outside tolerance window")

    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in signatures):
        raise WebhookSignatureError("Invalid Stripe webhook signature")


def _plan_from_price_id(price_id: Optional[str], settings: Settings) -> Optional[str]:
    if not price_id:
        return None
    if price_id in (settings.stripe_price_pro_seat, settings.stripe_price_pro_usage):
        return "pro"
    if price_id in (settings.stripe_price_enterprise_seat, settings.stripe_price_enterprise_usage):
        return "enterprise"
    return None


def _from_unix(ts: Any) -> Optional[datetime]:
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    return None


def _extract_subscription_items(
    sub: Dict[str, Any], settings: Settings
) -> Tuple[Optional[str], Optional[str], int, Optional[str]]:
    """Return `(seat_item_id, usage_item_id, seat_count, inferred_plan)`."""
    seat_item_id: Optional[str] = None
    usage_item_id: Optional[str] = None
    seat_count = 1
    inferred_plan: Optional[str] = None

    items = (sub.get("items") or {}).get("data") or []
    for item in items:
        price = item.get("price") or {}
        price_id = price.get("id")
        recurring = price.get("recurring") or {}
        usage_type = recurring.get("usage_type")
        if inferred_plan is None:
            inferred_plan = _plan_from_price_id(price_id, settings)
        if usage_type == "metered" or price_id in (
            settings.stripe_price_pro_usage,
            settings.stripe_price_enterprise_usage,
        ):
            usage_item_id = item.get("id")
        else:
            seat_item_id = item.get("id")
            if isinstance(item.get("quantity"), int) and item["quantity"] >= 1:
                seat_count = item["quantity"]

    return seat_item_id, usage_item_id, seat_count, inferred_plan


async def _find_account_for_event(
    session: AsyncSession,
    *,
    owner_email: Optional[str],
    customer_id: Optional[str],
    subscription_id: Optional[str],
) -> Optional[BillingAccount]:
    if owner_email:
        return await get_or_create_billing_account(session, owner_email)
    if subscription_id:
        acc = await session.scalar(
            select(BillingAccount).where(BillingAccount.stripe_subscription_id == subscription_id)
        )
        if acc is not None:
            return acc
    if customer_id:
        acc = await session.scalar(
            select(BillingAccount).where(BillingAccount.stripe_customer_id == customer_id)
        )
        if acc is not None:
            return acc
    return None


async def process_stripe_webhook_event(
    session: AsyncSession, event: Dict[str, Any], settings: Settings
) -> Dict[str, Any]:
    """Process a verified Stripe event idempotently."""
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    if not event_id or not event_type:
        raise ValueError("Webhook event is missing id or type")

    existing = await session.get(BillingEvent, event_id)
    if existing is not None:
        return {"processed": False, "duplicate": True, "event_id": event_id}

    obj = (event.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    owner_email = (
        metadata.get("owner_email")
        or obj.get("client_reference_id")
        or obj.get("customer_email")
    )
    if isinstance(owner_email, str):
        owner_email = owner_email.strip().lower() or None

    customer_id = obj.get("customer")
    subscription_id = obj.get("subscription") if event_type.startswith("checkout.") or event_type.startswith("invoice.") else obj.get("id") if event_type.startswith("customer.subscription.") else None

    account = await _find_account_for_event(
        session,
        owner_email=owner_email,
        customer_id=customer_id,
        subscription_id=subscription_id,
    )

    if account is not None:
        if customer_id and not account.stripe_customer_id:
            account.stripe_customer_id = customer_id

        if event_type == "checkout.session.completed":
            plan = metadata.get("plan")
            if plan in PAID_PLAN_IDS:
                account.plan = plan
            if subscription_id:
                account.stripe_subscription_id = subscription_id
            account.status = "active"
            account.seat_count = await count_account_seats(session, account.owner_email)

        elif event_type in ("customer.subscription.created", "customer.subscription.updated"):
            seat_item, usage_item, seats, inferred_plan = _extract_subscription_items(obj, settings)
            plan = metadata.get("plan") or inferred_plan
            if plan in PAID_PLAN_IDS:
                account.plan = plan
            account.stripe_subscription_id = obj.get("id") or account.stripe_subscription_id
            account.status = str(obj.get("status") or account.status)
            if seat_item:
                account.stripe_subscription_item_seat_id = seat_item
            if usage_item:
                account.stripe_subscription_item_usage_id = usage_item
            account.seat_count = seats
            account.current_period_start = _from_unix(obj.get("current_period_start"))
            account.current_period_end = _from_unix(obj.get("current_period_end"))
            account.cancel_at_period_end = bool(obj.get("cancel_at_period_end", False))

        elif event_type == "customer.subscription.deleted":
            account.plan = "free"
            account.status = "canceled"
            account.stripe_subscription_id = None
            account.stripe_subscription_item_seat_id = None
            account.stripe_subscription_item_usage_id = None
            account.cancel_at_period_end = False

        elif event_type == "invoice.payment_failed":
            account.status = "past_due"

        elif event_type in ("invoice.paid", "invoice.payment_succeeded"):
            if account.status == "past_due":
                account.status = "active"

    session.add(
        BillingEvent(
            id=event_id,
            event_type=event_type,
            owner_email=account.owner_email if account is not None else owner_email,
        )
    )
    await session.flush()
    return {
        "processed": True,
        "duplicate": False,
        "event_id": event_id,
        "event_type": event_type,
        "owner_email": account.owner_email if account is not None else owner_email,
    }


async def reconcile_project_usage_to_billing(
    session: AsyncSession,
    *,
    project: Project,
    settings: Settings,
    provider: Optional[StripeBillingProvider] = None,
    period_month: Optional[str] = None,
) -> Dict[str, Any]:
    """Sync unbilled span/LLM usage for `project` to Stripe, updating `billed_*` atomically.

    Guarantees usage matches billing without double-charging across retries or instances.
    """
    if not settings.is_hosted:
        raise BillingDisabledError("Self-hosted deployments do not sync usage to billing")

    period = period_month or current_period_month()
    usage = await get_usage_row(session, project_id=project.id, period_month=period)
    if usage is None or not project.owner_email:
        return {"synced_spans": 0, "synced_llm_calls": 0, "skipped": True}

    account = await session.get(BillingAccount, project.owner_email.strip().lower())
    if account is None or not account.stripe_customer_id:
        return {"synced_spans": 0, "synced_llm_calls": 0, "skipped": True}

    plan, overage_allowed = resolve_effective_plan(account, settings)
    if not overage_allowed:
        return {"synced_spans": 0, "synced_llm_calls": 0, "skipped": True}

    client = provider or build_stripe_provider(settings)
    synced_spans = 0
    synced_llm_calls = 0

    target_spans = billable_span_target(usage, plan, settings)
    delta_spans = max(0, target_spans - usage.billed_span_count)
    if delta_spans > 0:
        identifier = f"ar-spans-{project.id}-{period}-{target_spans}"
        if settings.stripe_meter_event_name:
            await client.report_meter_event(
                event_name=settings.stripe_meter_event_name,
                customer_id=account.stripe_customer_id,
                value=delta_spans,
                identifier=identifier,
            )
            usage.billed_span_count = target_spans
            synced_spans = delta_spans
        elif account.stripe_subscription_item_usage_id:
            await client.report_subscription_usage_record(
                subscription_item_id=account.stripe_subscription_item_usage_id,
                quantity=delta_spans,
                identifier=identifier,
            )
            usage.billed_span_count = target_spans
            synced_spans = delta_spans

    target_llm = billable_llm_target(usage, plan, settings)
    delta_llm = max(0, target_llm - usage.billed_llm_calls)
    if delta_llm > 0 and settings.stripe_llm_meter_event_name:
        identifier = f"ar-llm-{project.id}-{period}-{target_llm}"
        await client.report_meter_event(
            event_name=settings.stripe_llm_meter_event_name,
            customer_id=account.stripe_customer_id,
            value=delta_llm,
            identifier=identifier,
        )
        usage.billed_llm_calls = target_llm
        synced_llm_calls = delta_llm

    await session.flush()
    return {
        "synced_spans": synced_spans,
        "synced_llm_calls": synced_llm_calls,
        "billed_span_count": usage.billed_span_count,
        "billed_llm_calls": usage.billed_llm_calls,
        "skipped": False,
    }
