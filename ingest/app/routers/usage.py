from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from ..db import get_db
from ..deps import get_current_project
from ..metering import (
    QuotaStatus,
    compute_quota_status,
    count_account_seats,
    current_period_month,
    get_billing_account,
    get_usage_row,
)
from ..models import Project, Run, SpanModel
from ..plans import SELF_HOSTED_PLAN, resolve_effective_plan
from ..pricing import span_cost_usd

router = APIRouter(tags=["usage"])

MAX_SPANS_SCANNED = 20_000


class ModelCost(BaseModel):
    calls: int
    priced_calls: int
    cost_usd: float


class CostsOut(BaseModel):
    total_cost_usd: float
    by_model: Dict[str, ModelCost]
    unpriced_calls: int
    credit_budget_usd: float
    credit_remaining_usd: float
    credit_used_pct: float
    scanned_spans: int
    truncated: bool


@router.get("/v1/usage/costs", response_model=CostsOut)
async def get_costs(
    since: Optional[datetime] = Query(default=None, description="Only spans started at/after this time"),
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CostsOut:
    stmt = (
        select(SpanModel.input, SpanModel.output)
        .join(Run, Run.id == SpanModel.run_id)
        .where(Run.project_id == project.id, SpanModel.type == "llm")
        .order_by(SpanModel.started_at.desc())
        .limit(MAX_SPANS_SCANNED + 1)
    )
    if since is not None:
        stmt = stmt.where(SpanModel.started_at >= since)
    rows = (await db.execute(stmt)).all()
    truncated = len(rows) > MAX_SPANS_SCANNED
    rows = rows[:MAX_SPANS_SCANNED]

    calls: Dict[str, int] = defaultdict(int)
    priced: Dict[str, int] = defaultdict(int)
    cost: Dict[str, float] = defaultdict(float)
    unpriced = 0
    for span_input, span_output in rows:
        model = (
            (span_output or {}).get("model") if isinstance(span_output, dict) else None
        ) or (span_input.get("model") if isinstance(span_input, dict) else None) or "unknown"
        calls[model] += 1
        value = span_cost_usd(span_input, span_output)
        if value is None:
            unpriced += 1
        else:
            priced[model] += 1
            cost[model] += value

    total = round(sum(cost.values()), 6)
    budget = settings.meta_credit_budget_usd
    return CostsOut(
        total_cost_usd=total,
        by_model={
            m: ModelCost(calls=calls[m], priced_calls=priced[m], cost_usd=round(cost[m], 6))
            for m in calls
        },
        unpriced_calls=unpriced,
        credit_budget_usd=budget,
        credit_remaining_usd=round(budget - total, 6),
        credit_used_pct=round(100 * total / budget, 2) if budget else 0.0,
        scanned_spans=len(rows),
        truncated=truncated,
    )


class QuotaMetricOut(BaseModel):
    used: int
    limit: Optional[int]
    remaining: Optional[int]
    pct: float
    warning: Optional[str]
    exceeded: bool
    overage: int
    billed: int = 0


class UsageSummaryOut(BaseModel):
    project_id: str
    period_month: str
    deployment_mode: str
    metered: bool
    plan: str
    plan_name: str
    billing_status: str
    spans: QuotaMetricOut
    llm_spans: int
    llm_calls: QuotaMetricOut
    projects: QuotaMetricOut
    seats: QuotaMetricOut
    soft_warning: Optional[str]
    upgrade_url: Optional[str]


def _metric_out(q: QuotaStatus, *, billed: int = 0) -> QuotaMetricOut:
    return QuotaMetricOut(
        used=q.used,
        limit=q.limit,
        remaining=q.remaining,
        pct=q.pct,
        warning=q.warning,
        exceeded=q.exceeded,
        overage=q.overage,
        billed=billed,
    )


@router.get("/v1/usage/summary", response_model=UsageSummaryOut)
async def get_usage_summary(
    period: Optional[str] = Query(
        default=None, pattern=r"^\d{4}-\d{2}$", description="UTC month YYYY-MM (default: current)"
    ),
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UsageSummaryOut:
    period_month = period or current_period_month()
    if not settings.is_hosted:
        unlimited = QuotaMetricOut(
            used=0,
            limit=None,
            remaining=None,
            pct=0.0,
            warning=None,
            exceeded=False,
            overage=0,
            billed=0,
        )
        return UsageSummaryOut(
            project_id=project.id,
            period_month=period_month,
            deployment_mode="self_hosted",
            metered=False,
            plan=SELF_HOSTED_PLAN.id,
            plan_name=SELF_HOSTED_PLAN.name,
            billing_status="self_hosted",
            spans=unlimited,
            llm_spans=0,
            llm_calls=unlimited,
            projects=unlimited,
            seats=unlimited,
            soft_warning=None,
            upgrade_url=None,
        )

    usage = await get_usage_row(db, project_id=project.id, period_month=period_month)
    account = await get_billing_account(db, project.owner_email)
    plan, overage_allowed = resolve_effective_plan(account, settings)

    span_count = usage.span_count if usage else 0
    llm_span_count = usage.llm_span_count if usage else 0
    server_llm_calls = usage.server_llm_calls if usage else 0
    billed_spans = usage.billed_span_count if usage else 0
    billed_llm = usage.billed_llm_calls if usage else 0

    project_count = 1
    seat_count = 1
    if project.owner_email:
        project_count = int(
            await db.scalar(
                select(func.count()).select_from(Project).where(Project.owner_email == project.owner_email)
            )
            or 0
        )
        seat_count = await count_account_seats(db, project.owner_email)

    spans_q = compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period_month,
        metric="spans",
        used=span_count,
        limit=plan.monthly_spans,
        overage_allowed=overage_allowed,
        settings=settings,
    )
    llm_q = compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period_month,
        metric="llm_calls",
        used=server_llm_calls,
        limit=plan.monthly_llm_calls,
        overage_allowed=overage_allowed,
        settings=settings,
    )
    projects_q = compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period_month,
        metric="projects",
        used=project_count,
        limit=plan.max_projects,
        overage_allowed=False,
        settings=settings,
    )
    seats_q = compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period_month,
        metric="seats",
        used=seat_count,
        limit=plan.max_seats,
        overage_allowed=False,
        settings=settings,
    )

    warnings = [q.warning for q in (spans_q, llm_q, projects_q, seats_q) if q.warning]
    return UsageSummaryOut(
        project_id=project.id,
        period_month=period_month,
        deployment_mode="hosted",
        metered=True,
        plan=plan.id,
        plan_name=plan.name,
        billing_status=account.status if account else "active",
        spans=_metric_out(spans_q, billed=billed_spans if usage else 0),
        llm_spans=llm_span_count,
        llm_calls=_metric_out(llm_q, billed=billed_llm if usage else 0),
        projects=_metric_out(projects_q),
        seats=_metric_out(seats_q),
        soft_warning=warnings[0] if warnings else None,
        upgrade_url=settings.billing_upgrade_url,
    )
