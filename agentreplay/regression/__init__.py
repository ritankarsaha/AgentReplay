"""Mode B — Regression Replay + CI Gate.

Live LLM calls, mocked tools: run a regression case `trials` times, get a
pass rate, and evaluate it against a per-priority gate policy.
"""

from __future__ import annotations

from .ci import (
    CostGuardSummary,
    EnsembleCache,
    GateRunOutcome,
    case_cache_key,
    render_markdown_report,
    run_gate,
    validate_cost_guard,
)
from .client import fetch_active_cases, report_result
from .gate import (
    DEFAULT_THRESHOLDS,
    CaseVerdict,
    GateReport,
    ModelOutcome,
    PriorityThreshold,
    Verdict,
    evaluate_ensemble_gate,
    evaluate_gate,
    parse_models,
)
from .runner import (
    CaseRunResult,
    RegressionCase,
    TrialResult,
    classify_error_kind,
    model_override_mode,
    run_case,
    run_trial,
    validate_trials,
)

__all__ = [
    "RegressionCase",
    "TrialResult",
    "CaseRunResult",
    "run_case",
    "run_trial",
    "validate_trials",
    "classify_error_kind",
    "model_override_mode",
    "Verdict",
    "PriorityThreshold",
    "DEFAULT_THRESHOLDS",
    "ModelOutcome",
    "CaseVerdict",
    "GateReport",
    "parse_models",
    "evaluate_gate",
    "evaluate_ensemble_gate",
    "fetch_active_cases",
    "report_result",
    "CostGuardSummary",
    "EnsembleCache",
    "case_cache_key",
    "validate_cost_guard",
    "GateRunOutcome",
    "run_gate",
    "render_markdown_report",
]
