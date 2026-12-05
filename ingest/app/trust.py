"""Server-side trust input gathering and deterministic trust recomputation.

Reuses `controlplane.govern.trust.compute_trust` so the ingest API and client
governance SDK share a single scoring formula.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from controlplane.govern.trust import compute_trust

from .models import Agent, Incident, RegressionCase, Run, SpanModel, TestResult, TrustScore

RECENT_RUNS_WINDOW = 20
MAX_POLICY_SPANS_SCANNED = 5000
VIOLATION_KINDS = ("scope_violation", "spend_breach")


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@dataclass(frozen=True)
class TrustInputs:
    runs_count: int
    recent_failure_rate: float
    regression_pass_rate: float
    violation_times: List[datetime]


async def gather_trust_inputs(session: AsyncSession, *, project_id: str, agent_id: str) -> TrustInputs:
    """Gather the raw trust formula measurements for one registered agent."""
    policy_rows = (
        await session.execute(
            select(SpanModel.run_id, SpanModel.output)
            .join(Run, Run.id == SpanModel.run_id)
            .where(Run.project_id == project_id, SpanModel.type == "policy")
            .order_by(SpanModel.started_at.desc())
            .limit(MAX_POLICY_SPANS_SCANNED)
        )
    ).all()
    run_ids: List[str] = []
    for run_id, output in policy_rows:
        details = output.get("details") if isinstance(output, dict) else None
        if isinstance(details, dict) and details.get("agent_id") == agent_id and run_id not in run_ids:
            run_ids.append(run_id)

    failure_rate = 0.0
    if run_ids:
        recent = (
            await session.execute(
                select(Run.status).where(Run.id.in_(run_ids)).order_by(Run.started_at.desc()).limit(RECENT_RUNS_WINDOW)
            )
        ).scalars().all()
        failure_rate = sum(1 for s in recent if s in ("failure", "halted")) / len(recent) if recent else 0.0

    case_ids = (
        await session.execute(
            select(RegressionCase.id).where(RegressionCase.project_id == project_id, RegressionCase.status == "active")
        )
    ).scalars().all()
    verdicts: List[bool] = []
    for case_id in case_ids:
        latest = (
            await session.execute(
                select(TestResult.pass_rate)
                .where(TestResult.case_id == case_id)
                .order_by(TestResult.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            verdicts.append(latest >= 1.0)
    regression_rate = sum(verdicts) / len(verdicts) if verdicts else 1.0

    violations = (
        await session.execute(
            select(Incident.created_at).where(Incident.agent_id == agent_id, Incident.kind.in_(VIOLATION_KINDS))
        )
    ).scalars().all()

    return TrustInputs(
        runs_count=len(run_ids),
        recent_failure_rate=failure_rate,
        regression_pass_rate=regression_rate,
        violation_times=[_aware(v) for v in violations],
    )


async def recompute_agent_trust(
    session: AsyncSession,
    *,
    project_id: str,
    agent_id: str,
    trigger_run_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[TrustScore]:
    """Recompute and persist one agent's trust score.

    No insert if the newest row has the same score, band and trigger_run_id.
    Runs in a savepoint and never raises: a failed recompute must not roll back
    or fail the span/result write that triggered it. Returns None on failure.
    """
    try:
        async with session.begin_nested():
            inputs = await gather_trust_inputs(session, project_id=project_id, agent_id=agent_id)
            computed_at = _aware(now) or datetime.now(timezone.utc)
            result = compute_trust(**asdict(inputs), now=computed_at)

            latest = (
                await session.execute(
                    select(TrustScore)
                    .where(TrustScore.agent_id == agent_id)
                    .order_by(TrustScore.computed_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if (
                latest is not None
                and latest.score == result.score
                and latest.band == result.band
                and latest.trigger_run_id == trigger_run_id
            ):
                return latest

            row = TrustScore(
                id=str(uuid.uuid4()),
                agent_id=agent_id,
                score=result.score,
                band=result.band,
                components={**result.components, "cap_inr": result.cap_inr},
                computed_at=computed_at,
                trigger_run_id=trigger_run_id,
            )
            session.add(row)
            await session.flush()
            return row
    except Exception as exc:
        print(
            f"agentreplay-ingest: trust recompute failed for agent {agent_id} "
            f"(project {project_id}, trigger {trigger_run_id}): {exc!r}",
            file=sys.stderr,
        )
        return None


async def recompute_project_trust(
    session: AsyncSession, *, project_id: str, trigger_run_id: Optional[str] = None
) -> None:
    """Recompute trust scores for every registered agent in `project_id`."""
    agent_ids = (
        await session.execute(select(Agent.id).where(Agent.project_id == project_id).order_by(Agent.created_at))
    ).scalars().all()
    for agent_id in agent_ids:
        await recompute_agent_trust(session, project_id=project_id, agent_id=agent_id, trigger_run_id=trigger_run_id)
