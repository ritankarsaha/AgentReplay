"""Authoritative per-project monthly usage metering and quota enforcement.

All counters are stored in PostgreSQL (and SQLite in tests) so quotas are
enforced consistently across multiple ingest/worker instances and reconcile
cleanly with billing.

Self-hosted deployments (`not settings.is_hosted`) bypass metering and quota
enforcement completely.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .models import BillingAccount, Project, ProjectMember, ProjectMonthlyUsage, SpanModel
from .plans import PlanSpec, resolve_effective_plan


def current_period_month(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


def _insert(session: AsyncSession, table):
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        return pg_insert(table)
    return sqlite_insert(table)


@dataclass
class QuotaStatus:
    plan: str
    plan_name: str
    metered: bool
    period_month: str
    metric: str
    used: int
    limit: Optional[int]
    remaining: Optional[int]
    pct: float
    warning: Optional[str]
    exceeded: bool
    overage: int
    upgrade_url: str

    def to_headers(self) -> dict[str, str]:
        headers = {
            "X-AgentReplay-Plan": self.plan,
            "X-AgentReplay-Quota-Metric": self.metric,
            "X-AgentReplay-Quota-Period": self.period_month,
            "X-AgentReplay-Quota-Used": str(self.used),
        }
        if self.limit is not None:
            headers["X-AgentReplay-Quota-Limit"] = str(self.limit)
            headers["X-AgentReplay-Quota-Remaining"] = str(
                self.remaining if self.remaining is not None else 0
            )
        if self.warning:
            headers["X-AgentReplay-Quota-Warning"] = self.warning
        return headers


class QuotaExceededError(Exception):
    """Raised when an operation exceeds a hosted plan quota."""

    def __init__(self, status_info: QuotaStatus, detail: str, *, status_code: int = 402) -> None:
        super().__init__(detail)
        self.status = status_info
        self.detail = detail
        self.status_code = status_code

    def to_json_content(self) -> dict:
        return {
            "detail": self.detail,
            "code": "quota_exceeded",
            "metric": self.status.metric,
            "plan": self.status.plan,
            "used": self.status.used,
            "limit": self.status.limit,
            "period": self.status.period_month,
            "upgrade_url": self.status.upgrade_url,
        }

    def to_response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content=self.to_json_content(),
            headers=self.status.to_headers(),
        )


def compute_quota_status(
    *,
    plan: PlanSpec,
    metered: bool,
    period_month: str,
    metric: str,
    used: int,
    limit: Optional[int],
    overage_allowed: bool,
    settings: Settings,
) -> QuotaStatus:
    if not metered or limit is None:
        return QuotaStatus(
            plan=plan.id,
            plan_name=plan.name,
            metered=metered,
            period_month=period_month,
            metric=metric,
            used=used,
            limit=limit,
            remaining=None,
            pct=0.0,
            warning=None,
            exceeded=False,
            overage=0,
            upgrade_url=settings.billing_upgrade_url,
        )

    remaining = max(0, limit - used)
    overage = max(0, used - limit)
    pct = round(min(999.9, (100.0 * used / limit)), 1) if limit > 0 else 100.0
    exceeded = used > limit and not overage_allowed

    warning: Optional[str] = None
    warn_threshold = limit * settings.soft_warning_ratio
    if overage > 0 and overage_allowed:
        warning = (
            f"Monthly {metric.replace('_', ' ')} included quota exceeded "
            f"({used:,} / {limit:,} used on {plan.name}; metered overage applies)."
        )
    elif limit > 0 and used >= limit and not overage_allowed:
        warning = (
            f"Monthly {metric.replace('_', ' ')} limit reached "
            f"({used:,} / {limit:,} on {plan.name}). Upgrade at {settings.billing_upgrade_url}"
        )
    elif limit > 0 and used >= warn_threshold:
        warning = (
            f"Approaching monthly {metric.replace('_', ' ')} limit "
            f"({used:,} / {limit:,}, {pct:.0f}% used on {plan.name}). "
            f"Upgrade at {settings.billing_upgrade_url}"
        )

    return QuotaStatus(
        plan=plan.id,
        plan_name=plan.name,
        metered=metered,
        period_month=period_month,
        metric=metric,
        used=used,
        limit=limit,
        remaining=remaining,
        pct=pct,
        warning=warning,
        exceeded=exceeded,
        overage=overage,
        upgrade_url=settings.billing_upgrade_url,
    )


async def get_billing_account(
    session: AsyncSession, owner_email: Optional[str]
) -> Optional[BillingAccount]:
    if not owner_email:
        return None
    return await session.get(BillingAccount, owner_email.strip().lower())


async def get_or_create_billing_account(
    session: AsyncSession, owner_email: str
) -> BillingAccount:
    normalized = owner_email.strip().lower()
    table = BillingAccount.__table__
    stmt = (
        _insert(session, table)
        .values(owner_email=normalized, plan="free", status="active", seat_count=1)
        .on_conflict_do_nothing(index_elements=[table.c.owner_email])
    )
    await session.execute(stmt)
    account = await session.get(BillingAccount, normalized)
    assert account is not None
    return account


async def count_account_seats(session: AsyncSession, owner_email: str) -> int:
    """Count distinct users (owner + project members) across all owned projects."""
    normalized = owner_email.strip().lower()
    owned_ids = list(
        await session.scalars(select(Project.id).where(Project.owner_email == normalized))
    )
    emails: Set[str] = {normalized}
    if owned_ids:
        member_emails = await session.scalars(
            select(ProjectMember.email).where(ProjectMember.project_id.in_(owned_ids))
        )
        emails.update(e.strip().lower() for e in member_emails if e)
    return len(emails)


async def sync_account_seat_count(session: AsyncSession, owner_email: Optional[str]) -> int:
    if not owner_email:
        return 1
    seats = await count_account_seats(session, owner_email)
    account = await get_billing_account(session, owner_email)
    if account is not None and account.seat_count != seats:
        account.seat_count = seats
        await session.flush()
    return seats


async def ensure_and_lock_usage_row(
    session: AsyncSession, *, project_id: str, period_month: str
) -> ProjectMonthlyUsage:
    """Ensure the monthly meter row exists and lock it for update across instances."""
    table = ProjectMonthlyUsage.__table__
    stmt = (
        _insert(session, table)
        .values(
            project_id=project_id,
            period_month=period_month,
            span_count=0,
            llm_span_count=0,
            server_llm_calls=0,
            billed_span_count=0,
            billed_llm_calls=0,
        )
        .on_conflict_do_nothing(index_elements=[table.c.project_id, table.c.period_month])
    )
    await session.execute(stmt)

    query = select(ProjectMonthlyUsage).where(
        ProjectMonthlyUsage.project_id == project_id,
        ProjectMonthlyUsage.period_month == period_month,
    )
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        query = query.with_for_update()
    row = await session.scalar(query)
    assert row is not None
    return row


async def get_usage_row(
    session: AsyncSession, *, project_id: str, period_month: str
) -> Optional[ProjectMonthlyUsage]:
    return await session.get(ProjectMonthlyUsage, (project_id, period_month))


def deduplicate_spans_by_id(spans: Sequence) -> List:
    seen: Set[str] = set()
    unique = []
    for span in spans:
        if span.id in seen:
            continue
        seen.add(span.id)
        unique.append(span)
    return unique


async def find_new_spans(session: AsyncSession, spans: Sequence) -> List:
    """Return only spans whose `id` is not already stored (idempotent retries don't double-meter)."""
    unique = deduplicate_spans_by_id(spans)
    if not unique:
        return []
    ids = [s.id for s in unique]
    existing: Set[str] = set(
        await session.scalars(select(SpanModel.id).where(SpanModel.id.in_(ids)))
    )
    return [s for s in unique if s.id not in existing]


async def meter_and_check_span_quota(
    session: AsyncSession,
    *,
    project: Project,
    new_spans: Sequence,
    settings: Settings,
    now: Optional[datetime] = None,
) -> Optional[QuotaStatus]:
    """Check monthly span quota and return updated status (or None if self-hosted).

    Must be called after `find_new_spans` and before committing; locks the
    `(project.id, period_month)` row so concurrent requests across instances
    cannot race past the limit.
    """
    if not settings.is_hosted:
        return None

    period = current_period_month(now)
    usage = await ensure_and_lock_usage_row(session, project_id=project.id, period_month=period)
    account = await get_billing_account(session, project.owner_email)
    plan, overage_allowed = resolve_effective_plan(account, settings)

    delta_spans = len(new_spans)
    delta_llm_spans = sum(1 for s in new_spans if getattr(s, "type", None) == "llm")

    projected = usage.span_count + delta_spans
    if plan.monthly_spans is not None and not overage_allowed and projected > plan.monthly_spans:
        status_info = compute_quota_status(
            plan=plan,
            metered=True,
            period_month=period,
            metric="spans",
            used=usage.span_count,
            limit=plan.monthly_spans,
            overage_allowed=False,
            settings=settings,
        )
        raise QuotaExceededError(
            status_info,
            f"Monthly span limit exceeded ({usage.span_count:,} / {plan.monthly_spans:,} "
            f"spans used on the {plan.name} plan for {period}; batch requires {delta_spans:,} more). "
            f"Upgrade at {settings.billing_upgrade_url}",
        )

    if delta_spans > 0:
        usage.span_count += delta_spans
        usage.llm_span_count += delta_llm_spans
        if (
            plan.monthly_spans is not None
            and plan.monthly_spans > 0
            and usage.soft_warned_at is None
            and usage.span_count >= plan.monthly_spans * settings.soft_warning_ratio
        ):
            usage.soft_warned_at = now or datetime.now(timezone.utc)
        await session.flush()

    return compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period,
        metric="spans",
        used=usage.span_count,
        limit=plan.monthly_spans,
        overage_allowed=overage_allowed,
        settings=settings,
    )


async def check_and_consume_llm_quota(
    session: AsyncSession,
    *,
    project_id: str,
    settings: Settings,
    now: Optional[datetime] = None,
) -> Optional[QuotaStatus]:
    """Atomically check and consume 1 server-side LLM call for `project_id`."""
    if not settings.is_hosted:
        return None

    project = await session.get(Project, project_id)
    if project is None:
        return None

    period = current_period_month(now)
    usage = await ensure_and_lock_usage_row(session, project_id=project.id, period_month=period)
    account = await get_billing_account(session, project.owner_email)
    plan, overage_allowed = resolve_effective_plan(account, settings)

    projected = usage.server_llm_calls + 1
    if plan.monthly_llm_calls is not None and not overage_allowed and projected > plan.monthly_llm_calls:
        status_info = compute_quota_status(
            plan=plan,
            metered=True,
            period_month=period,
            metric="llm_calls",
            used=usage.server_llm_calls,
            limit=plan.monthly_llm_calls,
            overage_allowed=False,
            settings=settings,
        )
        raise QuotaExceededError(
            status_info,
            f"Monthly hosted LLM call limit exceeded ({usage.server_llm_calls:,} / "
            f"{plan.monthly_llm_calls:,} calls used on the {plan.name} plan for {period}). "
            f"Upgrade at {settings.billing_upgrade_url}",
        )

    usage.server_llm_calls += 1
    await session.flush()

    return compute_quota_status(
        plan=plan,
        metered=True,
        period_month=period,
        metric="llm_calls",
        used=usage.server_llm_calls,
        limit=plan.monthly_llm_calls,
        overage_allowed=overage_allowed,
        settings=settings,
    )


async def check_project_creation_quota(
    session: AsyncSession,
    *,
    owner_email: str,
    existing_count: int,
    settings: Settings,
) -> None:
    """Enforce plan project limit in hosted mode (402 with upgrade URL)."""
    if not settings.is_hosted:
        return
    account = await get_billing_account(session, owner_email)
    plan, _ = resolve_effective_plan(account, settings)
    if plan.max_projects is not None and existing_count >= plan.max_projects:
        period = current_period_month()
        status_info = compute_quota_status(
            plan=plan,
            metered=True,
            period_month=period,
            metric="projects",
            used=existing_count,
            limit=plan.max_projects,
            overage_allowed=False,
            settings=settings,
        )
        raise QuotaExceededError(
            status_info,
            f"Project limit reached ({existing_count} / {plan.max_projects} on the {plan.name} plan). "
            f"Upgrade at {settings.billing_upgrade_url}",
        )


async def check_seat_addition_quota(
    session: AsyncSession,
    *,
    owner_email: Optional[str],
    candidate_email: str,
    settings: Settings,
) -> int:
    """Verify adding `candidate_email` fits within the owner's plan seat limit."""
    if not settings.is_hosted or not owner_email:
        return 1
    normalized_owner = owner_email.strip().lower()
    normalized_candidate = candidate_email.strip().lower()
    owned_ids = list(
        await session.scalars(select(Project.id).where(Project.owner_email == normalized_owner))
    )
    emails: Set[str] = {normalized_owner}
    if owned_ids:
        member_emails = await session.scalars(
            select(ProjectMember.email).where(ProjectMember.project_id.in_(owned_ids))
        )
        emails.update(e.strip().lower() for e in member_emails if e)
    projected_seats = len(emails | {normalized_candidate})

    account = await get_billing_account(session, normalized_owner)
    plan, _ = resolve_effective_plan(account, settings)
    if plan.max_seats is not None and projected_seats > plan.max_seats:
        period = current_period_month()
        status_info = compute_quota_status(
            plan=plan,
            metered=True,
            period_month=period,
            metric="seats",
            used=len(emails),
            limit=plan.max_seats,
            overage_allowed=False,
            settings=settings,
        )
        raise QuotaExceededError(
            status_info,
            f"Seat limit reached ({len(emails)} / {plan.max_seats} seats on the {plan.name} plan). "
            f"Upgrade at {settings.billing_upgrade_url}",
        )
    return projected_seats


def billable_span_target(usage: ProjectMonthlyUsage, plan: PlanSpec, settings: Settings) -> int:
    """Return the cumulative span count that should be reported to Stripe for this period."""
    if settings.stripe_meter_mode == "total":
        return usage.span_count
    included = plan.monthly_spans or 0
    return max(0, usage.span_count - included)


def billable_llm_target(usage: ProjectMonthlyUsage, plan: PlanSpec, settings: Settings) -> int:
    if settings.stripe_meter_mode == "total":
        return usage.server_llm_calls
    included = plan.monthly_llm_calls or 0
    return max(0, usage.server_llm_calls - included)
