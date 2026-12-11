"""Regression gate policy/verdict.

Turns a batch of `CaseRunResult`s into a per-case verdict and one overall
verdict the CI gate blocks (or doesn't) on, using per-priority pass-rate
thresholds. A case with zero trials is `INSUFFICIENT_EVIDENCE`, never a
silent pass. Baseline-vs-candidate delta comparison is not implemented —
there's no stored "last known-good" result per case to diff against yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple, Union

from .runner import CaseRunResult


class Verdict(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FRAGILE = "fragile"
    FAIL = "fail"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True)
class PriorityThreshold:
    """`fail_below`: a pass rate strictly below this blocks the gate.
    `warn_below`: below this (but >= `fail_below`) is a non-blocking warning.
    """

    fail_below: float
    warn_below: float = 1.0


DEFAULT_THRESHOLDS: Dict[str, PriorityThreshold] = {
    "P0": PriorityThreshold(fail_below=1.0, warn_below=1.0),
    "P1": PriorityThreshold(fail_below=2 / 3, warn_below=1.0),
    "P2": PriorityThreshold(fail_below=0.0, warn_below=1.0),
}


@dataclass(frozen=True)
class ModelOutcome:
    model: str
    trials: int
    valid_trials: int
    passes: int
    infra_errors: int
    pass_rate: float
    status: str
    reason: str
    cached: bool = False
    skipped_reason: Optional[str] = None
    cost_usd: float = 0.0


@dataclass
class CaseVerdict:
    case_id: str
    title: str
    priority: str
    trials: int
    passes: int
    pass_rate: float
    verdict: Verdict
    reason: str
    model_outcomes: Dict[str, ModelOutcome] = field(default_factory=dict)
    current_model: Optional[str] = None
    fragile: bool = False
    stable: bool = False


@dataclass
class GateReport:
    case_verdicts: List[CaseVerdict]
    overall: Verdict
    models: List[str] = field(default_factory=list)
    current_model: Optional[str] = None
    fail_on_fragile: bool = False

    @property
    def blocking(self) -> bool:
        if self.overall is Verdict.FAIL:
            return True
        if self.fail_on_fragile and self.overall is Verdict.FRAGILE:
            return True
        return False

    @property
    def fragile_cases(self) -> List[CaseVerdict]:
        return [cv for cv in self.case_verdicts if cv.fragile]

    @property
    def stable_cases(self) -> List[CaseVerdict]:
        return [cv for cv in self.case_verdicts if cv.stable]


def parse_models(models: Optional[Union[str, Sequence[str]]]) -> List[str]:
    if models is None:
        return []
    raw_items: List[str]
    if isinstance(models, str):
        raw_items = models.replace("\r", "\n").replace("\n", ",").split(",")
    else:
        raw_items = []
        for item in models:
            raw_items.extend(str(item).split(","))
    cleaned = [item.strip() for item in raw_items if item and item.strip()]
    return list(dict.fromkeys(cleaned))


def _threshold_for(
    priority: str, thresholds: Dict[str, PriorityThreshold]
) -> PriorityThreshold:
    return thresholds.get(
        priority,
        DEFAULT_THRESHOLDS.get(priority, PriorityThreshold(fail_below=1.0)),
    )


def _overall_verdict(case_verdicts: List[CaseVerdict]) -> Verdict:
    if any(cv.verdict is Verdict.FAIL for cv in case_verdicts):
        return Verdict.FAIL
    if any(cv.verdict is Verdict.FRAGILE for cv in case_verdicts):
        return Verdict.FRAGILE
    if any(cv.verdict is Verdict.WARN for cv in case_verdicts):
        return Verdict.WARN
    if any(cv.verdict is Verdict.INSUFFICIENT_EVIDENCE for cv in case_verdicts):
        return Verdict.INSUFFICIENT_EVIDENCE
    return Verdict.PASS


def _verdict_for_case(
    result: CaseRunResult, thresholds: Dict[str, PriorityThreshold]
) -> CaseVerdict:
    if result.trials < 0:
        raise ValueError(f"trials must be non-negative, got {result.trials!r}")
    valid_trials = result.valid_trials
    if result.trials == 0 or valid_trials == 0:
        if result.infra_errors > 0:
            reason = (
                f"0/{result.trials} valid trials completed "
                f"({result.infra_errors} infrastructure error(s)) — treat as insufficient evidence"
            )
        elif result.skipped_reason:
            reason = (
                f"0 trials were run ({result.skipped_reason}) — "
                "treat as unproven, not passing"
            )
        else:
            reason = "0 trials were run for this case — treat as unproven, not passing"
        return CaseVerdict(
            case_id=result.case_id,
            title=result.title,
            priority=result.priority,
            trials=result.trials,
            passes=0,
            pass_rate=0.0,
            verdict=Verdict.INSUFFICIENT_EVIDENCE,
            reason=reason,
        )

    threshold = _threshold_for(result.priority, thresholds)
    rate = result.valid_pass_rate

    if rate < threshold.fail_below:
        verdict = Verdict.FAIL
        reason = (
            f"pass rate {result.passes}/{valid_trials} is below the "
            f"{threshold.fail_below:.0%} {result.priority} blocking threshold"
        )
    elif result.infra_errors > 0:
        verdict = Verdict.INSUFFICIENT_EVIDENCE
        reason = (
            f"{result.passes}/{valid_trials} valid trials passed "
            f"({result.infra_errors} infrastructure error(s)) — incomplete evidence"
        )
    elif rate < threshold.warn_below:
        verdict = Verdict.WARN
        reason = (
            f"pass rate {result.passes}/{valid_trials} is below a clean sweep "
            f"({threshold.warn_below:.0%}) but at/above the {result.priority} blocking threshold"
        )
    else:
        verdict = Verdict.PASS
        reason = f"pass rate {result.passes}/{valid_trials} meets the {result.priority} threshold"

    return CaseVerdict(
        case_id=result.case_id,
        title=result.title,
        priority=result.priority,
        trials=result.trials,
        passes=result.passes,
        pass_rate=rate,
        verdict=verdict,
        reason=reason,
        stable=verdict is Verdict.PASS,
    )


def _model_outcome_from_result(
    result: CaseRunResult, threshold: PriorityThreshold
) -> ModelOutcome:
    valid_trials = result.valid_trials
    rate = result.valid_pass_rate

    if result.trials == 0 and result.skipped_reason:
        status = "missing"
        reason = f"skipped ({result.skipped_reason})"
    elif valid_trials == 0 and result.infra_errors > 0:
        status = "error"
        reason = f"0/{result.trials} valid trials ({result.infra_errors} infrastructure error(s))"
    elif valid_trials == 0:
        status = "missing"
        reason = "0 trials run"
    elif rate < threshold.fail_below or (threshold.fail_below == 0.0 and result.passes == 0):
        status = "fail"
        reason = f"failed ({result.passes}/{valid_trials})"
    elif result.infra_errors > 0:
        status = "error"
        reason = (
            f"incomplete ({result.passes}/{valid_trials} valid passed, "
            f"{result.infra_errors} infrastructure error(s))"
        )
    elif rate < threshold.warn_below:
        status = "warn"
        reason = f"warn ({result.passes}/{valid_trials})"
    else:
        status = "pass"
        reason = f"passed ({result.passes}/{valid_trials})"

    return ModelOutcome(
        model=result.model or "",
        trials=result.trials,
        valid_trials=valid_trials,
        passes=result.passes,
        infra_errors=result.infra_errors,
        pass_rate=rate,
        status=status,
        reason=reason,
        cached=result.cached,
        skipped_reason=result.skipped_reason,
        cost_usd=result.cost_usd,
    )


def evaluate_gate(
    results: List[CaseRunResult],
    *,
    thresholds: Optional[Dict[str, PriorityThreshold]] = None,
    fail_on_fragile: bool = False,
) -> GateReport:
    """Overall verdict is the worst of any case's verdict: FAIL > FRAGILE > WARN >
    INSUFFICIENT_EVIDENCE > PASS.
    """
    active_thresholds = thresholds or DEFAULT_THRESHOLDS
    case_verdicts = [_verdict_for_case(r, active_thresholds) for r in results]
    return GateReport(
        case_verdicts=case_verdicts,
        overall=_overall_verdict(case_verdicts),
        fail_on_fragile=fail_on_fragile,
    )


def evaluate_ensemble_gate(
    results: List[CaseRunResult],
    *,
    models: Sequence[str],
    current_model: Optional[str] = None,
    thresholds: Optional[Dict[str, PriorityThreshold]] = None,
    fail_on_fragile: bool = False,
    case_order: Optional[Sequence[str]] = None,
    case_metadata: Optional[Dict[str, Tuple[str, str]]] = None,
) -> GateReport:
    ordered_models = parse_models(models)
    if not ordered_models:
        return evaluate_gate(
            results, thresholds=thresholds, fail_on_fragile=fail_on_fragile
        )

    primary_model = (current_model or "").strip() or ordered_models[0]
    if primary_model not in ordered_models:
        ordered_models = [primary_model, *ordered_models]

    active_thresholds = thresholds or DEFAULT_THRESHOLDS

    if len(ordered_models) == 1:
        for r in results:
            if r.model is not None and r.model != primary_model:
                raise ValueError(
                    f"unexpected model {r.model!r} not in configured models {ordered_models!r}"
                )
        single_verdicts = []
        for r in results:
            cv = _verdict_for_case(r, active_thresholds)
            threshold = _threshold_for(r.priority, active_thresholds)
            outcome = _model_outcome_from_result(
                CaseRunResult(
                    case_id=r.case_id,
                    title=r.title,
                    priority=r.priority,
                    trials=r.trials,
                    passes=r.passes,
                    trial_results=r.trial_results,
                    model=primary_model,
                    infra_errors=r.infra_errors,
                    cached=r.cached,
                    skipped_reason=r.skipped_reason,
                    cost_usd=r.cost_usd,
                    llm_calls=r.llm_calls,
                ),
                threshold,
            )
            cv.model_outcomes = {primary_model: outcome}
            cv.current_model = primary_model
            single_verdicts.append(cv)
        return GateReport(
            case_verdicts=single_verdicts,
            overall=_overall_verdict(single_verdicts),
            models=ordered_models,
            current_model=primary_model,
            fail_on_fragile=fail_on_fragile,
        )

    by_case_model: Dict[Tuple[str, str], CaseRunResult] = {}
    meta: Dict[str, Tuple[str, str]] = dict(case_metadata or {})
    discovered_case_ids: List[str] = []

    for r in results:
        if r.trials < 0:
            raise ValueError(f"trials must be non-negative, got {r.trials!r}")
        if not r.model:
            raise ValueError(
                f"CaseRunResult for {r.case_id!r} must specify model in ensemble evaluation"
            )
        if r.model not in ordered_models:
            raise ValueError(
                f"unexpected model {r.model!r} not in configured models {ordered_models!r}"
            )
        key = (r.case_id, r.model)
        if key in by_case_model:
            raise ValueError(
                f"duplicate result for case {r.case_id!r} and model {r.model!r}"
            )
        by_case_model[key] = r
        if r.case_id not in meta:
            meta[r.case_id] = (r.title, r.priority)
        if r.case_id not in discovered_case_ids:
            discovered_case_ids.append(r.case_id)

    if case_order is not None:
        ordered_case_ids = list(dict.fromkeys(case_order))
        for cid in discovered_case_ids:
            if cid not in ordered_case_ids:
                ordered_case_ids.append(cid)
    else:
        ordered_case_ids = discovered_case_ids

    case_verdicts: List[CaseVerdict] = []
    for case_id in ordered_case_ids:
        title, priority = meta.get(case_id, (case_id, "P1"))
        threshold = _threshold_for(priority, active_thresholds)
        outcomes: Dict[str, ModelOutcome] = {}
        for m in ordered_models:
            run_res = by_case_model.get((case_id, m))
            if run_res is None:
                outcomes[m] = ModelOutcome(
                    model=m,
                    trials=0,
                    valid_trials=0,
                    passes=0,
                    infra_errors=0,
                    pass_rate=0.0,
                    status="missing",
                    reason="no result recorded for model",
                )
            else:
                outcomes[m] = _model_outcome_from_result(run_res, threshold)

        current_outcome = outcomes[primary_model]
        current_result = by_case_model.get((case_id, primary_model))
        others = [outcomes[m] for m in ordered_models if m != primary_model]

        fragile = False
        stable = False

        if current_outcome.status in ("missing", "error"):
            verdict = Verdict.INSUFFICIENT_EVIDENCE
            reason = f"{primary_model}: {current_outcome.reason}"
        elif current_outcome.status == "fail":
            base = _verdict_for_case(current_result, active_thresholds)
            verdict = base.verdict
            reason = f"{primary_model}: {base.reason}"
        else:
            failing_others = [o for o in others if o.status == "fail"]
            incomplete_others = [o for o in others if o.status in ("error", "missing")]
            warning_others = [o for o in others if o.status == "warn"]

            if failing_others:
                verdict = Verdict.FRAGILE
                fragile = True
                passing_models = [primary_model] + [
                    o.model for o in others if o.status in ("pass", "warn")
                ]
                passed_desc = ", ".join(
                    f"{m} ({outcomes[m].passes}/{outcomes[m].valid_trials})"
                    for m in passing_models
                )
                failed_desc = ", ".join(
                    f"{o.model} ({o.passes}/{o.valid_trials})" for o in failing_others
                )
                reason = f"passed on {passed_desc}; diverged on {failed_desc}"
                if incomplete_others:
                    inc_list = ", ".join(o.model for o in incomplete_others)
                    reason = f"{reason}; incomplete on {inc_list}"
            elif incomplete_others:
                verdict = Verdict.INSUFFICIENT_EVIDENCE
                inc_desc = ", ".join(f"{o.model} ({o.reason})" for o in incomplete_others)
                reason = (
                    f"{primary_model} passed ({current_outcome.passes}/{current_outcome.valid_trials}), "
                    f"but ensemble coverage incomplete: {inc_desc}"
                )
            elif current_outcome.status == "warn" or warning_others:
                verdict = Verdict.WARN
                warn_models = [
                    o.model for o in [current_outcome, *others] if o.status == "warn"
                ]
                reason = f"below clean sweep on {', '.join(warn_models)}"
            else:
                verdict = Verdict.PASS
                stable = True
                reason = (
                    f"passed across all {len(ordered_models)} models "
                    f"({', '.join(ordered_models)})"
                )

        case_verdicts.append(
            CaseVerdict(
                case_id=case_id,
                title=title,
                priority=priority,
                trials=current_outcome.trials,
                passes=current_outcome.passes,
                pass_rate=current_result.pass_rate if current_result else 0.0,
                verdict=verdict,
                reason=reason,
                model_outcomes=outcomes,
                current_model=primary_model,
                fragile=fragile,
                stable=stable,
            )
        )

    return GateReport(
        case_verdicts=case_verdicts,
        overall=_overall_verdict(case_verdicts),
        models=ordered_models,
        current_model=primary_model,
        fail_on_fragile=fail_on_fragile,
    )
