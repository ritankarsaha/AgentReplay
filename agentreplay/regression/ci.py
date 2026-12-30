"""CI gate orchestration: `agentreplay/gate@v1`.

Fetches active regression cases, runs each against this checkout's agent
code (Mode B), evaluates the gate verdict, and renders a Markdown report.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ..fingerprint import compute_fingerprint
from ..replay.exceptions import TraceFetchError
from .client import fetch_active_cases, report_result
from .gate import (
    DEFAULT_THRESHOLDS,
    GateReport,
    ModelOutcome,
    Verdict,
    evaluate_ensemble_gate,
    evaluate_gate,
    parse_models,
)
from .runner import CaseRunResult, RegressionCase, TrialResult, run_case, validate_trials

_VERDICT_ICON = {
    Verdict.PASS: "✅",
    Verdict.WARN: "⚠️",
    Verdict.FRAGILE: "🔶",
    Verdict.FAIL: "❌",
    Verdict.INSUFFICIENT_EVIDENCE: "❔",
}

_MODEL_STATUS_ICON = {
    "pass": "✅",
    "warn": "⚠️",
    "fail": "❌",
    "error": "❔",
    "missing": "❔",
}

_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


@dataclass
class CostGuardSummary:
    calls_used: int = 0
    max_calls: Optional[int] = None
    cost_usd: float = 0.0
    max_budget_usd: Optional[float] = None
    cache_hits: int = 0
    cache_misses: int = 0
    skipped_executions: int = 0


@dataclass
class GateRunOutcome:
    case_results: List[CaseRunResult]
    report: GateReport
    report_errors: List[str]
    ensemble_results: List[CaseRunResult] = field(default_factory=list)
    cost_summary: Optional[CostGuardSummary] = None


def case_cache_key(
    case: RegressionCase,
    *,
    model: Optional[str],
    trials: int,
    agent_version: Optional[str],
) -> str:
    return compute_fingerprint(
        {
            "case_id": case.case_id,
            "entrypoint": case.entrypoint,
            "recorded_input": case.recorded_input,
            "tool_spans": case.tool_spans,
            "assertion_spec": case.assertion_spec,
            "priority": case.priority,
            "model": model,
            "trials": trials,
            "agent_version": agent_version,
        }
    )


class EnsembleCache:
    def __init__(self, cache_dir: Union[str, Path]) -> None:
        self.cache_dir = Path(cache_dir)

    def _entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def get(
        self,
        case: RegressionCase,
        *,
        model: Optional[str],
        trials: int,
        agent_version: Optional[str],
    ) -> Optional[CaseRunResult]:
        key = case_cache_key(
            case, model=model, trials=trials, agent_version=agent_version
        )
        path = self._entry_path(key)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            trial_results = [
                TrialResult(
                    trial=int(t["trial"]),
                    passed=bool(t["passed"]),
                    error=t.get("error"),
                    duration_ms=float(t.get("duration_ms", 0.0)),
                    model=t.get("model", model),
                    error_kind=t.get("error_kind"),
                    cost_usd=t.get("cost_usd"),
                    llm_calls=0,
                )
                for t in data.get("trial_results", [])
            ]
            return CaseRunResult(
                case_id=str(data["case_id"]),
                title=str(data["title"]),
                priority=str(data["priority"]),
                trials=int(data["trials"]),
                passes=int(data["passes"]),
                trial_results=trial_results,
                model=data.get("model", model),
                infra_errors=int(data.get("infra_errors", 0)),
                cached=True,
                cost_usd=0.0,
                llm_calls=0,
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def put(
        self,
        case: RegressionCase,
        result: CaseRunResult,
        *,
        model: Optional[str],
        trials: int,
        agent_version: Optional[str],
    ) -> None:
        if (
            result.trials <= 0
            or result.infra_errors > 0
            or result.valid_trials != result.trials
            or result.skipped_reason is not None
        ):
            return
        key = case_cache_key(
            case, model=model, trials=trials, agent_version=agent_version
        )
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "case_id": result.case_id,
            "title": result.title,
            "priority": result.priority,
            "trials": result.trials,
            "passes": result.passes,
            "model": result.model,
            "infra_errors": result.infra_errors,
            "trial_results": [
                {
                    "trial": t.trial,
                    "passed": t.passed,
                    "error": t.error,
                    "duration_ms": t.duration_ms,
                    "model": t.model,
                    "error_kind": t.error_kind,
                    "cost_usd": t.cost_usd,
                }
                for t in result.trial_results
            ],
        }
        self._entry_path(key).write_text(
            json.dumps(payload, sort_keys=True), encoding="utf-8"
        )


def validate_cost_guard(
    max_calls: Optional[int], max_budget_usd: Optional[float]
) -> None:
    if max_calls is not None:
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 0:
            raise ValueError(f"max_calls must be a non-negative integer, got {max_calls!r}")
    if max_budget_usd is not None:
        if (
            isinstance(max_budget_usd, bool)
            or not isinstance(max_budget_usd, (int, float))
            or max_budget_usd < 0
        ):
            raise ValueError(
                f"max_budget_usd must be a non-negative number, got {max_budget_usd!r}"
            )


def _prioritized_cases(cases: Sequence[RegressionCase]) -> List[RegressionCase]:
    return [
        case
        for _, case in sorted(
            enumerate(cases),
            key=lambda item: (_PRIORITY_RANK.get(item[1].priority, 3), item[0]),
        )
    ]


def run_gate(
    *,
    endpoint: str,
    api_key: str,
    trials: int = 3,
    agent_version: Optional[str] = None,
    thresholds: Optional[dict] = None,
    models: Optional[Union[str, Sequence[str]]] = None,
    current_model: Optional[str] = None,
    max_calls: Optional[int] = None,
    max_budget_usd: Optional[float] = None,
    cache_dir: Optional[Union[str, Path]] = None,
    fail_on_fragile: bool = False,
) -> GateRunOutcome:
    """Raises `ValueError` if `trials < 1` before touching the network.
    Raises `TraceFetchError` only if fetching the case list itself fails.
    Reporting each result back is best-effort — failures land in `report_errors`
    rather than affecting the already-decided verdict.
    """
    validate_trials(trials)
    validate_cost_guard(max_calls, max_budget_usd)

    ordered_models = parse_models(models)
    primary_model = (current_model or "").strip() or (
        ordered_models[0] if ordered_models else None
    )
    if primary_model and primary_model not in ordered_models:
        ordered_models = [primary_model, *ordered_models]

    cases = fetch_active_cases(endpoint=endpoint, api_key=api_key, status="active")

    if (
        not ordered_models
        and max_calls is None
        and max_budget_usd is None
        and cache_dir is None
    ):
        case_results = [run_case(case, trials=trials) for case in cases]
        report = evaluate_gate(
            case_results,
            thresholds=thresholds or DEFAULT_THRESHOLDS,
            fail_on_fragile=fail_on_fragile,
        )
        report_errors = _report_results(
            case_results,
            report=report,
            endpoint=endpoint,
            api_key=api_key,
            agent_version=agent_version,
        )
        return GateRunOutcome(
            case_results=case_results, report=report, report_errors=report_errors
        )

    target_models: List[Optional[str]] = (
        list(ordered_models) if ordered_models else [None]
    )
    scheduled_models: List[Optional[str]] = (
        [primary_model, *[m for m in target_models if m != primary_model]]
        if primary_model is not None and primary_model in target_models
        else target_models
    )
    cache = EnsembleCache(cache_dir) if cache_dir is not None else None
    summary = CostGuardSummary(
        max_calls=max_calls,
        max_budget_usd=float(max_budget_usd) if max_budget_usd is not None else None,
    )
    results_map: Dict[Tuple[str, Optional[str]], CaseRunResult] = {}
    scheduled_cases = _prioritized_cases(cases)

    for model in scheduled_models:
        for case in scheduled_cases:
            cached_result = (
                cache.get(
                    case, model=model, trials=trials, agent_version=agent_version
                )
                if cache is not None
                else None
            )
            if cached_result is not None:
                summary.cache_hits += 1
                results_map[(case.case_id, model)] = cached_result
                continue
            if cache is not None:
                summary.cache_misses += 1

            if max_calls is not None and summary.calls_used + trials > max_calls:
                summary.skipped_executions += 1
                results_map[(case.case_id, model)] = CaseRunResult(
                    case_id=case.case_id,
                    title=case.title,
                    priority=case.priority,
                    trials=0,
                    passes=0,
                    model=model,
                    skipped_reason="max_calls_reached",
                )
                continue

            if max_budget_usd is not None and summary.cost_usd >= max_budget_usd:
                summary.skipped_executions += 1
                results_map[(case.case_id, model)] = CaseRunResult(
                    case_id=case.case_id,
                    title=case.title,
                    priority=case.priority,
                    trials=0,
                    passes=0,
                    model=model,
                    skipped_reason="budget_exceeded",
                )
                continue

            if model is None:
                result = run_case(case, trials=trials)
            else:
                result = run_case(case, trials=trials, model=model)
                if result.model is None:
                    result.model = model

            calls = result.llm_calls if result.llm_calls > 0 else result.trials
            summary.calls_used += calls
            summary.cost_usd = round(summary.cost_usd + result.cost_usd, 6)

            if cache is not None:
                cache.put(
                    case,
                    result,
                    model=model,
                    trials=trials,
                    agent_version=agent_version,
                )

            results_map[(case.case_id, model)] = result

    case_results = [results_map[(case.case_id, primary_model)] for case in cases]
    ensemble_results = [
        results_map[(case.case_id, model)]
        for case in cases
        for model in target_models
    ]

    if ordered_models:
        report = evaluate_ensemble_gate(
            ensemble_results,
            models=ordered_models,
            current_model=primary_model,
            thresholds=thresholds or DEFAULT_THRESHOLDS,
            fail_on_fragile=fail_on_fragile,
            case_order=[c.case_id for c in cases],
            case_metadata={c.case_id: (c.title, c.priority) for c in cases},
        )
    else:
        report = evaluate_gate(
            case_results,
            thresholds=thresholds or DEFAULT_THRESHOLDS,
            fail_on_fragile=fail_on_fragile,
        )

    report_errors = _report_results(
        case_results,
        report=report,
        endpoint=endpoint,
        api_key=api_key,
        agent_version=agent_version,
    )
    return GateRunOutcome(
        case_results=case_results,
        report=report,
        report_errors=report_errors,
        ensemble_results=ensemble_results if ordered_models else [],
        cost_summary=summary,
    )


def _report_results(
    case_results: Sequence[CaseRunResult],
    *,
    report: GateReport,
    endpoint: str,
    api_key: str,
    agent_version: Optional[str],
) -> List[str]:
    report_errors: List[str] = []
    verdict_by_case = {cv.case_id: cv.verdict.value for cv in report.case_verdicts}
    for result in case_results:
        try:
            report_result(
                result,
                endpoint=endpoint,
                api_key=api_key,
                agent_version=agent_version,
                verdict=verdict_by_case.get(result.case_id),
            )
        except TraceFetchError as exc:
            report_errors.append(str(exc))
    return report_errors


def _escape_table_cell(value: str) -> str:
    """Escape pipes and collapse line breaks so Markdown table rows stay intact."""
    return (
        value.replace("\r\n", " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("|", "\\|")
    )


def _format_model_cell(outcome: Optional[ModelOutcome]) -> str:
    if outcome is None:
        return "❔ missing"
    icon = _MODEL_STATUS_ICON.get(outcome.status, "❔")
    if outcome.status == "missing":
        label = (
            f"skipped ({outcome.skipped_reason})"
            if outcome.skipped_reason
            else "missing"
        )
        return _escape_table_cell(f"{icon} {label}")
    if outcome.status == "error":
        return _escape_table_cell(
            f"{icon} error ({outcome.passes}/{outcome.valid_trials}, {outcome.infra_errors} err)"
        )
    suffix = " (cached)" if outcome.cached else ""
    return _escape_table_cell(f"{icon} {outcome.passes}/{outcome.valid_trials}{suffix}")


def render_markdown_report(outcome: GateRunOutcome) -> str:
    lines = [
        f"## AgentReplay regression gate — {_VERDICT_ICON[outcome.report.overall]} `{outcome.report.overall.value}`",
        "",
    ]

    is_ensemble = len(outcome.report.models) > 1
    if is_ensemble:
        stable_count = sum(1 for cv in outcome.report.case_verdicts if cv.stable)
        fragile_count = sum(1 for cv in outcome.report.case_verdicts if cv.fragile)
        fail_count = sum(
            1 for cv in outcome.report.case_verdicts if cv.verdict is Verdict.FAIL
        )
        incomplete_count = sum(
            1
            for cv in outcome.report.case_verdicts
            if cv.verdict is Verdict.INSUFFICIENT_EVIDENCE
        )
        model_list = ", ".join(outcome.report.models)
        lines.append(
            f"Ensemble models: {model_list} (current: {outcome.report.current_model}) "
            f"| Stable: {stable_count} | Fragile: {fragile_count} "
            f"| Failing: {fail_count} | Incomplete: {incomplete_count}"
        )
        lines.append("")

    lines.extend(
        [
            "| Priority | Case | Pass rate | Verdict | Reason |",
            "|---|---|---|---|---|",
        ]
    )
    for cv in outcome.report.case_verdicts:
        lines.append(
            f"| {_escape_table_cell(cv.priority)} | {_escape_table_cell(cv.title)} | "
            f"{cv.passes}/{cv.trials} | "
            f"{_VERDICT_ICON[cv.verdict]} {cv.verdict.value} | {_escape_table_cell(cv.reason)} |"
        )

    if not outcome.report.case_verdicts:
        lines.append("| — | *(no active regression cases registered)* | — | — | — |")

    if is_ensemble and outcome.report.case_verdicts:
        models = outcome.report.models
        header = "| Case | Verdict | " + " | ".join(_escape_table_cell(m) for m in models) + " |"
        sep = "|---|---|" + "|".join("---" for _ in models) + "|"
        lines.extend(["", "### Cross-model breakdown", "", header, sep])
        for cv in outcome.report.case_verdicts:
            cells = [_format_model_cell(cv.model_outcomes.get(m)) for m in models]
            lines.append(
                f"| {_escape_table_cell(cv.title)} | {_VERDICT_ICON[cv.verdict]} {cv.verdict.value} | "
                + " | ".join(cells)
                + " |"
            )

    if outcome.cost_summary is not None:
        cs = outcome.cost_summary
        parts = [f"calls: {cs.calls_used}" + (f"/{cs.max_calls}" if cs.max_calls is not None else "")]
        if cs.cost_usd > 0 or cs.max_budget_usd is not None:
            budget_part = f"cost: ${cs.cost_usd:.4f}"
            if cs.max_budget_usd is not None:
                budget_part += f"/${cs.max_budget_usd:.4f}"
            parts.append(budget_part)
        if cs.cache_hits or cs.cache_misses:
            parts.append(f"cache hits: {cs.cache_hits}")
        if cs.skipped_executions:
            parts.append(f"skipped by cost guard: {cs.skipped_executions}")
        lines.extend(["", f"Cost guard: {' | '.join(parts)}"])

    if outcome.report_errors:
        lines.append("")
        lines.append("<details><summary>Result-reporting warnings (non-blocking)</summary>")
        lines.append("")
        for err in outcome.report_errors:
            lines.append(f"- {err}")
        lines.append("")
        lines.append("</details>")

    return "\n".join(lines)