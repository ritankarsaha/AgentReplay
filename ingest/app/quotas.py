from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from typing import Any, Optional

from .config import Settings
from .models import Project

DEFAULT_PLAN = "default"


@dataclass(frozen=True)
class PlanQuota:
    plan: str
    ingest_rate_limit_per_min: int
    ingest_ip_rate_limit_per_min: int
    api_rate_limit_per_min: int
    api_ip_rate_limit_per_min: int
    llm_rate_limit_per_hour: int
    llm_ip_rate_limit_per_hour: int
    llm_daily_spend_cap_usd: float
    llm_daily_unpriced_call_cap: int
    max_spans_per_batch: int
    max_projects_per_user: int


def _nonneg_int(value: Any, fallback: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    val = int(value)
    return val if val >= minimum else fallback


def _nonneg_float(value: Any, fallback: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    val = float(value)
    return val if math.isfinite(val) and val >= 0.0 else fallback


def default_quota(settings: Settings) -> PlanQuota:
    return PlanQuota(
        plan=DEFAULT_PLAN,
        ingest_rate_limit_per_min=_nonneg_int(settings.ingest_rate_limit_per_min, 600),
        ingest_ip_rate_limit_per_min=_nonneg_int(settings.ingest_ip_rate_limit_per_min, 1200),
        api_rate_limit_per_min=_nonneg_int(settings.api_rate_limit_per_min, 300),
        api_ip_rate_limit_per_min=_nonneg_int(settings.api_ip_rate_limit_per_min, 600),
        llm_rate_limit_per_hour=_nonneg_int(settings.llm_rate_limit_per_hour, 30),
        llm_ip_rate_limit_per_hour=_nonneg_int(settings.llm_ip_rate_limit_per_hour, 60),
        llm_daily_spend_cap_usd=_nonneg_float(settings.llm_daily_spend_cap_usd, 10.0),
        llm_daily_unpriced_call_cap=_nonneg_int(settings.llm_daily_unpriced_call_cap, 20),
        max_spans_per_batch=_nonneg_int(settings.max_spans_per_batch, 1000, minimum=1),
        max_projects_per_user=_nonneg_int(settings.max_projects_per_user, 5),
    )


def load_plan_quotas(settings: Settings) -> dict[str, PlanQuota]:
    base = default_quota(settings)
    quotas: dict[str, PlanQuota] = {DEFAULT_PLAN: base}
    raw = settings.plan_quotas_json
    if not raw:
        return quotas
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        print(f"agentreplay-ingest: ignoring invalid plan_quotas_json: {exc}", file=sys.stderr)
        return quotas
    if not isinstance(parsed, dict):
        return quotas
    for raw_name, spec in parsed.items():
        if not isinstance(raw_name, str) or not isinstance(spec, dict):
            continue
        name = raw_name.strip().lower()
        if not name:
            continue
        quotas[name] = PlanQuota(
            plan=name,
            ingest_rate_limit_per_min=_nonneg_int(
                spec.get("ingest_rate_limit_per_min"), base.ingest_rate_limit_per_min
            ),
            ingest_ip_rate_limit_per_min=_nonneg_int(
                spec.get("ingest_ip_rate_limit_per_min"), base.ingest_ip_rate_limit_per_min
            ),
            api_rate_limit_per_min=_nonneg_int(
                spec.get("api_rate_limit_per_min"), base.api_rate_limit_per_min
            ),
            api_ip_rate_limit_per_min=_nonneg_int(
                spec.get("api_ip_rate_limit_per_min"), base.api_ip_rate_limit_per_min
            ),
            llm_rate_limit_per_hour=_nonneg_int(
                spec.get("llm_rate_limit_per_hour"), base.llm_rate_limit_per_hour
            ),
            llm_ip_rate_limit_per_hour=_nonneg_int(
                spec.get("llm_ip_rate_limit_per_hour"), base.llm_ip_rate_limit_per_hour
            ),
            llm_daily_spend_cap_usd=_nonneg_float(
                spec.get("llm_daily_spend_cap_usd"), base.llm_daily_spend_cap_usd
            ),
            llm_daily_unpriced_call_cap=_nonneg_int(
                spec.get("llm_daily_unpriced_call_cap"), base.llm_daily_unpriced_call_cap
            ),
            max_spans_per_batch=_nonneg_int(
                spec.get("max_spans_per_batch"), base.max_spans_per_batch, minimum=1
            ),
            max_projects_per_user=_nonneg_int(
                spec.get("max_projects_per_user"), base.max_projects_per_user
            ),
        )
    return quotas


def quota_for_plan(plan: Optional[str], settings: Settings) -> PlanQuota:
    quotas = load_plan_quotas(settings)
    if not isinstance(plan, str):
        return quotas[DEFAULT_PLAN]
    normalized = plan.strip().lower()
    if not normalized:
        return quotas[DEFAULT_PLAN]
    return quotas.get(normalized, quotas[DEFAULT_PLAN])


def quota_for_project(project: Optional[Project], settings: Settings) -> PlanQuota:
    if project is None:
        return default_quota(settings)
    return quota_for_plan(getattr(project, "plan", None), settings)
