"""Billing plans, Stripe checkout/portal sessions, webhook ingestion, and usage sync."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from . import crud
from .billing import (
    BillingDisabledError,
    BillingNotConfiguredError,
    BillingProviderError,
    WebhookSignatureError,
    build_stripe_provider,
    process_stripe_webhook_event,
    reconcile_project_usage_to_billing,
    verify_stripe_signature,
)
from .config import Settings, get_settings
from .db import get_db
from .deps import ViewerUser, get_viewer_user
from .metering import (
    billable_llm_target,
    billable_span_target,
    count_account_seats,
    current_period_month,
    get_billing_account,
    get_or_create_billing_account,
    get_usage_row,
)
from .plans import SELF_HOSTED_PLAN, get_plan_catalog, resolve_effective_plan

router = APIRouter(tags=["billing"])


class PlanOut(BaseModel):
    id: str
    name: str
    monthly_spans: Optional[int]
    monthly_llm_calls: Optional[int]
    max_projects: Optional[int]
    max_seats: Optional[int]
    price_per_seat_usd: int
    overage_price_per_1k_spans_usd: Optional[float]
    allow_overage: bool
    description: str


class PlanCatalogOut(BaseModel):
    hosted: bool
    deployment_mode: str
    plans: List[PlanOut]


class ProjectUsageRowOut(BaseModel):
    project_id: str
    project_name: str
    period_month: str
    span_count: int
    llm_span_count: int
    server_llm_calls: int
    billed_span_count: int
    billable_span_target: int
    billed_llm_calls: int
    billable_llm_target: int


class BillingAccountOut(BaseModel):
    hosted: bool
    deployment_mode: str
    stripe_configured: bool
    portal_available: bool
    owner_email: str
    plan: str
    plan_name: str
    status: str
    seat_count: int
    project_count: int
    max_projects: Optional[int]
    max_seats: Optional[int]
    monthly_spans_limit: Optional[int]
    monthly_llm_calls_limit: Optional[int]
    allow_overage: bool
    current_period_start: Optional[datetime]
    current_period_end: Optional[datetime]
    cancel_at_period_end: bool
    period_month: str
    projects_usage: List[ProjectUsageRowOut]


class CheckoutRequest(BaseModel):
    plan: Literal["pro", "enterprise"]
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CheckoutOut(BaseModel):
    session_id: str
    url: str


class PortalRequest(BaseModel):
    return_url: Optional[str] = None


class PortalOut(BaseModel):
    url: str


class SyncUsageOut(BaseModel):
    period_month: str
    synced_spans: int
    synced_llm_calls: int
    projects_synced: int


def _require_hosted(settings: Settings) -> None:
    if not settings.is_hosted:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Billing is disabled on self-hosted deployments",
        )


@router.get("/v1/billing/plans", response_model=PlanCatalogOut)
async def list_plans(settings: Settings = Depends(get_settings)) -> PlanCatalogOut:
    if not settings.is_hosted:
        return PlanCatalogOut(
            hosted=False,
            deployment_mode="self_hosted",
            plans=[PlanOut(**SELF_HOSTED_PLAN.__dict__)],
        )
    catalog = get_plan_catalog(settings)
    return PlanCatalogOut(
        hosted=True,
        deployment_mode="hosted",
        plans=[PlanOut(**spec.__dict__) for spec in catalog.values()],
    )


@router.get("/v1/billing/account", response_model=BillingAccountOut)
async def get_my_billing_account(
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> BillingAccountOut:
    period = current_period_month()
    owned = await crud.list_projects_for_owner(db, owner_email=user.email)
    if not settings.is_hosted:
        return BillingAccountOut(
            hosted=False,
            deployment_mode="self_hosted",
            stripe_configured=False,
            portal_available=False,
            owner_email=user.email,
            plan=SELF_HOSTED_PLAN.id,
            plan_name=SELF_HOSTED_PLAN.name,
            status="self_hosted",
            seat_count=1,
            project_count=len(owned),
            max_projects=None,
            max_seats=None,
            monthly_spans_limit=None,
            monthly_llm_calls_limit=None,
            allow_overage=False,
            current_period_start=None,
            current_period_end=None,
            cancel_at_period_end=False,
            period_month=period,
            projects_usage=[],
        )

    account = await get_billing_account(db, user.email)
    plan, overage_allowed = resolve_effective_plan(account, settings)
    seats = await count_account_seats(db, user.email)

    usage_rows: List[ProjectUsageRowOut] = []
    for proj in owned:
        u = await get_usage_row(db, project_id=proj.id, period_month=period)
        span_count = u.span_count if u else 0
        llm_span_count = u.llm_span_count if u else 0
        server_llm_calls = u.server_llm_calls if u else 0
        billed_spans = u.billed_span_count if u else 0
        billed_llm = u.billed_llm_calls if u else 0
        target_spans = billable_span_target(u, plan, settings) if u else 0
        target_llm = billable_llm_target(u, plan, settings) if u else 0
        usage_rows.append(
            ProjectUsageRowOut(
                project_id=proj.id,
                project_name=proj.name,
                period_month=period,
                span_count=span_count,
                llm_span_count=llm_span_count,
                server_llm_calls=server_llm_calls,
                billed_span_count=billed_spans,
                billable_span_target=target_spans,
                billed_llm_calls=billed_llm,
                billable_llm_target=target_llm,
            )
        )

    return BillingAccountOut(
        hosted=True,
        deployment_mode="hosted",
        stripe_configured=settings.stripe_configured,
        portal_available=bool(settings.stripe_configured and account and account.stripe_customer_id),
        owner_email=user.email,
        plan=plan.id,
        plan_name=plan.name,
        status=account.status if account else "active",
        seat_count=seats,
        project_count=len(owned),
        max_projects=plan.max_projects,
        max_seats=plan.max_seats,
        monthly_spans_limit=plan.monthly_spans,
        monthly_llm_calls_limit=plan.monthly_llm_calls,
        allow_overage=overage_allowed,
        current_period_start=account.current_period_start if account else None,
        current_period_end=account.current_period_end if account else None,
        cancel_at_period_end=account.cancel_at_period_end if account else False,
        period_month=period,
        projects_usage=usage_rows,
    )


@router.post("/v1/billing/checkout", response_model=CheckoutOut)
async def create_checkout_session(
    body: CheckoutRequest,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CheckoutOut:
    _require_hosted(settings)
    try:
        provider = build_stripe_provider(settings)
    except BillingDisabledError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except BillingNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))

    seat_price_id = (
        settings.stripe_price_pro_seat
        if body.plan == "pro"
        else settings.stripe_price_enterprise_seat
    )
    usage_price_id = (
        settings.stripe_price_pro_usage
        if body.plan == "pro"
        else settings.stripe_price_enterprise_usage
    )
    if not seat_price_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Stripe price ID is not configured for the {body.plan} plan",
        )

    account = await get_or_create_billing_account(db, user.email)
    seats = await count_account_seats(db, user.email)
    account.seat_count = seats

    try:
        if not account.stripe_customer_id:
            account.stripe_customer_id = await provider.create_customer(email=user.email)
            await db.flush()
        session_id, url = await provider.create_checkout_session(
            customer_id=account.stripe_customer_id,
            owner_email=user.email,
            plan=body.plan,
            seat_price_id=seat_price_id,
            usage_price_id=usage_price_id,
            seat_count=seats,
            success_url=body.success_url or settings.resolved_billing_success_url,
            cancel_url=body.cancel_url or settings.resolved_billing_cancel_url,
        )
    except BillingProviderError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))

    return CheckoutOut(session_id=session_id, url=url)


@router.post("/v1/billing/portal", response_model=PortalOut)
async def create_portal_session(
    body: PortalRequest,
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> PortalOut:
    _require_hosted(settings)
    try:
        provider = build_stripe_provider(settings)
    except BillingDisabledError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except BillingNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))

    account = await get_billing_account(db, user.email)
    if account is None or not account.stripe_customer_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "No billing customer exists yet — subscribe to a paid plan first.",
        )

    try:
        url = await provider.create_portal_session(
            customer_id=account.stripe_customer_id,
            return_url=body.return_url or settings.resolved_billing_portal_return_url,
        )
    except BillingProviderError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))

    return PortalOut(url=url)


@router.post("/v1/billing/sync", response_model=SyncUsageOut)
async def sync_usage_to_billing(
    user: ViewerUser = Depends(get_viewer_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> SyncUsageOut:
    """Reconcile all unbilled monthly usage for the signed-in owner's projects to Stripe."""
    _require_hosted(settings)
    try:
        provider = build_stripe_provider(settings)
    except BillingDisabledError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except BillingNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))

    period = current_period_month()
    owned = await crud.list_projects_for_owner(db, owner_email=user.email)
    total_spans = 0
    total_llm = 0
    projects_synced = 0
    for proj in owned:
        try:
            res = await reconcile_project_usage_to_billing(
                db, project=proj, settings=settings, provider=provider, period_month=period
            )
        except BillingProviderError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
        if not res.get("skipped"):
            projects_synced += 1
            total_spans += int(res.get("synced_spans", 0))
            total_llm += int(res.get("synced_llm_calls", 0))

    return SyncUsageOut(
        period_month=period,
        synced_spans=total_spans,
        synced_llm_calls=total_llm,
        projects_synced=projects_synced,
    )


@router.post("/v1/billing/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(default=None, alias="Stripe-Signature"),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Dict[str, object]:
    _require_hosted(settings)
    payload = await request.body()
    try:
        verify_stripe_signature(payload, stripe_signature, settings.stripe_webhook_secret)
    except WebhookSignatureError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))

    try:
        event = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid JSON payload: {exc}")

    try:
        result = await process_stripe_webhook_event(db, event, settings)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))

    return {"received": True, **result}
