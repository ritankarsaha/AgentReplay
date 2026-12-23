"""Subscription plans and tier limits (Issue #158).

Self-hosted deployments always resolve to the unmetered `self_hosted` plan and
never enforce quotas or contact external billing providers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from .config import Settings

if TYPE_CHECKING:
    from .models import BillingAccount


@dataclass(frozen=True)
class PlanSpec:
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


SELF_HOSTED_PLAN = PlanSpec(
    id="self_hosted",
    name="Self-hosted",
    monthly_spans=None,
    monthly_llm_calls=None,
    max_projects=None,
    max_seats=None,
    price_per_seat_usd=0,
    overage_price_per_1k_spans_usd=None,
    allow_overage=False,
    description="Self-hosted deployments are unmetered and never phone home.",
)

PAID_PLAN_IDS = ("pro", "enterprise")


def get_plan_catalog(settings: Settings) -> Dict[str, PlanSpec]:
    """Return the plan catalog configured for this deployment."""
    return {
        "free": PlanSpec(
            id="free",
            name="Free",
            monthly_spans=settings.free_plan_monthly_spans,
            monthly_llm_calls=settings.free_plan_monthly_llm_calls,
            max_projects=settings.free_plan_max_projects,
            max_seats=settings.free_plan_max_seats,
            price_per_seat_usd=0,
            overage_price_per_1k_spans_usd=None,
            allow_overage=False,
            description="1 project, 5,000 spans/month, 50 hosted LLM calls/month.",
        ),
        "pro": PlanSpec(
            id="pro",
            name="Pro",
            monthly_spans=250_000,
            monthly_llm_calls=2_500,
            max_projects=10,
            max_seats=25,
            price_per_seat_usd=29,
            overage_price_per_1k_spans_usd=0.50,
            allow_overage=True,
            description="Up to 10 projects, 250k spans/month included per project, metered overage.",
        ),
        "enterprise": PlanSpec(
            id="enterprise",
            name="Enterprise",
            monthly_spans=2_000_000,
            monthly_llm_calls=20_000,
            max_projects=100,
            max_seats=100,
            price_per_seat_usd=79,
            overage_price_per_1k_spans_usd=0.35,
            allow_overage=True,
            description="Up to 100 projects, 2M spans/month included per project, priority support.",
        ),
    }


def get_plan(plan_id: str, settings: Settings) -> PlanSpec:
    if not settings.is_hosted:
        return SELF_HOSTED_PLAN
    catalog = get_plan_catalog(settings)
    return catalog.get(plan_id, catalog["free"])


def resolve_effective_plan(
    account: Optional["BillingAccount"], settings: Settings
) -> Tuple[PlanSpec, bool]:
    """Return `(effective_plan, overage_allowed)` for a billing account.

    Canceled or unpaid subscriptions fall back to the Free tier quotas.
    Past-due subscriptions retain their base plan limits without metered overage.
    """
    if not settings.is_hosted:
        return SELF_HOSTED_PLAN, False
    catalog = get_plan_catalog(settings)
    if account is None or account.plan not in catalog or account.plan == "free":
        return catalog["free"], False
    plan = catalog[account.plan]
    if account.status in ("active", "trialing"):
        return plan, plan.allow_overage
    if account.status == "past_due":
        return plan, False
    return catalog["free"], False
