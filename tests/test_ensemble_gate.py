from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import openai
import pytest

from agentreplay import cli
from agentreplay.fingerprint import compute_fingerprint
from agentreplay.regression import ci as ci_module
from agentreplay.regression.ci import (
    CostGuardSummary,
    EnsembleCache,
    GateRunOutcome,
    case_cache_key,
    render_markdown_report,
    run_gate,
)
from agentreplay.regression.gate import (
    CaseVerdict,
    GateReport,
    PriorityThreshold,
    Verdict,
    evaluate_ensemble_gate,
    evaluate_gate,
    parse_models,
)
from agentreplay.regression.runner import (
    CaseRunResult,
    RegressionCase,
    TrialResult,
    classify_error_kind,
    model_override_mode,
    run_case,
    run_trial,
)
from agentreplay.serialize import safe_serialize
from agentreplay.testgen.assertions import SemanticJudgeNotConfigured
from agentreplay.typed_serialize import to_typed_json


def _tool_span(name: str, args: tuple, kwargs: dict, output) -> dict:
    payload = safe_serialize({"args": list(args), "kwargs": kwargs})
    fingerprint = compute_fingerprint({"tool": name, "input": payload})
    return {
        "id": f"span-{name}",
        "run_id": "run-1",
        "parent_id": None,
        "type": "tool",
        "name": name,
        "input": payload,
        "output": to_typed_json(output),
        "error": None,
        "started_at": "2026-01-01T00:00:00+00:00",
        "duration_ms": 1.0,
        "fingerprint": fingerprint,
    }


_LOOKUP_SPAN = _tool_span("lookup", ("hello",), {}, "mocked")


def _case(
    case_id: str = "case-1",
    priority: str = "P0",
    title: str = "case title",
    entrypoint: str = "_ensemble_fixture:agent_by_model",
    assertion_spec=None,
) -> RegressionCase:
    if assertion_spec is None:
        assertion_spec = {
            "must_call_tools": ["lookup"],
            "no_exception": True,
            "output_checks": [{"path": "answer", "op": "eq", "value": "ok"}],
        }
    return RegressionCase(
        case_id=case_id,
        title=title,
        entrypoint=entrypoint,
        recorded_input={"query": "hello"},
        tool_spans=[_LOOKUP_SPAN],
        assertion_spec=assertion_spec,
        priority=priority,
    )


def _model_result(
    case_id: str,
    model: str,
    *,
    priority: str = "P0",
    trials: int = 3,
    passes: int = 3,
    infra_errors: int = 0,
    skipped_reason: str = None,
    cached: bool = False,
    cost_usd: float = 0.0,
) -> CaseRunResult:
    trial_results = []
    for i in range(trials):
        if i < passes:
            trial_results.append(TrialResult(trial=i, passed=True, model=model))
        elif i < passes + infra_errors:
            trial_results.append(
                TrialResult(
                    trial=i,
                    passed=False,
                    error="TimeoutError: timed out",
                    model=model,
                    error_kind="infrastructure",
                )
            )
        else:
            trial_results.append(
                TrialResult(
                    trial=i,
                    passed=False,
                    error="assertion failed",
                    model=model,
                    error_kind="agent",
                )
            )
    return CaseRunResult(
        case_id=case_id,
        title=f"Title {case_id}",
        priority=priority,
        trials=trials,
        passes=passes,
        trial_results=trial_results,
        model=model,
        infra_errors=infra_errors,
        skipped_reason=skipped_reason,
        cached=cached,
        cost_usd=cost_usd,
    )


def test_parse_models_handles_strings_lists_newlines_and_duplicates():
    assert parse_models(None) == []
    assert parse_models("") == []
    assert parse_models("  ") == []
    assert parse_models("model-a, model-b\nmodel-a, , model-c") == [
        "model-a",
        "model-b",
        "model-c",
    ]
    assert parse_models(["model-a", "model-b, model-a"]) == ["model-a", "model-b"]


def test_ensemble_all_models_pass_is_stable_and_not_blocking():
    results = [
        _model_result("c1", "model-a", trials=3, passes=3),
        _model_result("c1", "model-b", trials=3, passes=3),
        _model_result("c1", "model-c", trials=3, passes=3),
    ]
    report = evaluate_ensemble_gate(
        results, models=["model-a", "model-b", "model-c"], current_model="model-a"
    )
    assert report.overall is Verdict.PASS
    assert report.blocking is False
    cv = report.case_verdicts[0]
    assert cv.verdict is Verdict.PASS
    assert cv.stable is True
    assert cv.fragile is False
    assert len(report.stable_cases) == 1
    assert report.fragile_cases == []


def test_ensemble_current_passes_other_fails_is_fragile_and_non_blocking_by_default():
    results = [
        _model_result("c1", "model-a", priority="P0", trials=3, passes=3),
        _model_result("c1", "model-b", priority="P0", trials=3, passes=1),
        _model_result("c1", "model-c", priority="P0", trials=3, passes=3),
    ]
    report = evaluate_ensemble_gate(
        results, models=["model-a", "model-b", "model-c"], current_model="model-a"
    )
    assert report.overall is Verdict.FRAGILE
    assert report.blocking is False
    cv = report.case_verdicts[0]
    assert cv.verdict is Verdict.FRAGILE
    assert cv.fragile is True
    assert cv.stable is False
    assert cv.model_outcomes["model-a"].status == "pass"
    assert cv.model_outcomes["model-b"].status == "fail"
    assert cv.model_outcomes["model-c"].status == "pass"
    assert "model-a" in cv.reason
    assert "model-b" in cv.reason


def test_ensemble_fail_on_fragile_opt_in_blocks():
    results = [
        _model_result("c1", "model-a", trials=3, passes=3),
        _model_result("c1", "model-b", trials=3, passes=0),
    ]
    report = evaluate_ensemble_gate(
        results, models=["model-a", "model-b"], fail_on_fragile=True
    )
    assert report.overall is Verdict.FRAGILE
    assert report.blocking is True


def test_ensemble_p2_current_passes_other_zero_passes_is_fragile():
    results = [
        _model_result("c2", "model-a", priority="P2", trials=3, passes=3),
        _model_result("c2", "model-b", priority="P2", trials=3, passes=0),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    assert report.overall is Verdict.FRAGILE
    assert report.case_verdicts[0].fragile is True


def test_ensemble_current_model_fails_is_fail_not_fragile():
    for other_passes in (0, 3):
        results = [
            _model_result("c1", "model-a", priority="P0", trials=3, passes=1),
            _model_result("c1", "model-b", priority="P0", trials=3, passes=other_passes),
        ]
        report = evaluate_ensemble_gate(
            results, models=["model-a", "model-b"], current_model="model-a"
        )
        assert report.overall is Verdict.FAIL
        assert report.blocking is True
        assert report.case_verdicts[0].verdict is Verdict.FAIL
        assert report.case_verdicts[0].fragile is False


def test_ensemble_all_models_fail_preserves_fail_semantics():
    results = [
        _model_result("c1", "model-a", priority="P1", trials=3, passes=0),
        _model_result("c1", "model-b", priority="P1", trials=3, passes=0),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    assert report.overall is Verdict.FAIL
    assert report.blocking is True
    assert report.case_verdicts[0].fragile is False


def test_ensemble_single_model_preserves_standard_gate_behavior():
    results = [_model_result("c1", "model-a", priority="P0", trials=3, passes=3)]
    report = evaluate_ensemble_gate(results, models=["model-a"])
    assert report.overall is Verdict.PASS
    assert report.case_verdicts[0].fragile is False
    assert report.case_verdicts[0].stable is True

    fail_results = [_model_result("c1", "model-a", priority="P0", trials=3, passes=2)]
    fail_report = evaluate_ensemble_gate(fail_results, models=["model-a"])
    assert fail_report.overall is Verdict.FAIL
    assert fail_report.blocking is True


def test_ensemble_infra_error_or_timeout_on_other_model_is_insufficient_evidence_not_pass_or_fail():
    results = [
        _model_result("c1", "model-a", priority="P0", trials=3, passes=3),
        _model_result("c1", "model-b", priority="P0", trials=3, passes=0, infra_errors=3),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    assert report.overall is Verdict.INSUFFICIENT_EVIDENCE
    assert report.blocking is False
    cv = report.case_verdicts[0]
    assert cv.verdict is Verdict.INSUFFICIENT_EVIDENCE
    assert cv.stable is False
    assert cv.fragile is False
    assert cv.model_outcomes["model-b"].status == "error"


def test_ensemble_partial_infra_error_with_valid_passes_is_not_classified_as_regression():
    results = [
        _model_result("c1", "model-a", priority="P0", trials=3, passes=3),
        _model_result("c1", "model-b", priority="P0", trials=3, passes=2, infra_errors=1),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    assert report.overall is Verdict.INSUFFICIENT_EVIDENCE
    assert report.blocking is False
    assert report.case_verdicts[0].model_outcomes["model-b"].status == "error"


def test_ensemble_infra_error_plus_another_model_agent_failure_is_fragile():
    results = [
        _model_result("c1", "model-a", priority="P0", trials=3, passes=3),
        _model_result("c1", "model-b", priority="P0", trials=3, passes=0, infra_errors=3),
        _model_result("c1", "model-c", priority="P0", trials=3, passes=0, infra_errors=0),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b", "model-c"])
    assert report.overall is Verdict.FRAGILE
    assert report.case_verdicts[0].fragile is True
    assert "incomplete on model-b" in report.case_verdicts[0].reason


def test_ensemble_missing_model_result_is_not_pass():
    results = [_model_result("c1", "model-a", priority="P0", trials=3, passes=3)]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    assert report.overall is Verdict.INSUFFICIENT_EVIDENCE
    assert report.blocking is False
    cv = report.case_verdicts[0]
    assert cv.model_outcomes["model-b"].status == "missing"
    assert cv.stable is False


def test_ensemble_does_not_mix_different_cases_and_is_deterministic():
    c1_a = _model_result("case-1", "model-a", trials=3, passes=3)
    c1_b = _model_result("case-1", "model-b", trials=3, passes=3)
    c2_a = _model_result("case-2", "model-a", trials=3, passes=3)
    c2_b = _model_result("case-2", "model-b", trials=3, passes=0)

    r1 = evaluate_ensemble_gate([c1_a, c1_b, c2_a, c2_b], models=["model-a", "model-b"])
    r2 = evaluate_ensemble_gate(
        [c2_b, c1_b, c2_a, c1_a],
        models=["model-a", "model-b"],
        case_order=["case-1", "case-2"],
    )

    assert [cv.case_id for cv in r1.case_verdicts] == ["case-1", "case-2"]
    assert [cv.verdict for cv in r1.case_verdicts] == [Verdict.PASS, Verdict.FRAGILE]
    assert [cv.verdict for cv in r2.case_verdicts] == [Verdict.PASS, Verdict.FRAGILE]
    assert r1.overall == r2.overall == Verdict.FRAGILE


def test_ensemble_missing_on_case_two_never_borrows_from_case_one():
    results = [
        _model_result("case-1", "model-a", trials=3, passes=3),
        _model_result("case-1", "model-b", trials=3, passes=3),
        _model_result("case-2", "model-a", trials=3, passes=3),
    ]
    report = evaluate_ensemble_gate(results, models=["model-a", "model-b"])
    by_id = {cv.case_id: cv for cv in report.case_verdicts}
    assert by_id["case-1"].verdict is Verdict.PASS
    assert by_id["case-2"].verdict is Verdict.INSUFFICIENT_EVIDENCE
    assert by_id["case-2"].model_outcomes["model-b"].status == "missing"


def test_ensemble_rejects_unlabeled_duplicate_or_unexpected_results():
    with pytest.raises(ValueError, match="must specify model"):
        evaluate_ensemble_gate(
            [CaseRunResult(case_id="c1", title="c1", priority="P0", trials=1, passes=1)],
            models=["model-a", "model-b"],
        )

    with pytest.raises(ValueError, match="duplicate result"):
        evaluate_ensemble_gate(
            [
                _model_result("c1", "model-a"),
                _model_result("c1", "model-a"),
            ],
            models=["model-a", "model-b"],
        )

    with pytest.raises(ValueError, match="unexpected model"):
        evaluate_ensemble_gate(
            [_model_result("c1", "unknown-model")],
            models=["model-a", "model-b"],
        )


def test_classify_error_kind_distinguishes_infra_and_agent_errors():
    req = httpx.Request("POST", "https://example.com")
    resp = httpx.Response(429, request=req)
    assert classify_error_kind(TimeoutError("t")) == "infrastructure"
    assert classify_error_kind(ConnectionError("c")) == "infrastructure"
    assert classify_error_kind(httpx.ReadTimeout("rt")) == "infrastructure"
    assert classify_error_kind(openai.APITimeoutError(request=req)) == "infrastructure"
    assert (
        classify_error_kind(
            anthropic.RateLimitError("rate limited", response=resp, body=None)
        )
        == "infrastructure"
    )
    assert classify_error_kind(SemanticJudgeNotConfigured("missing key")) == "infrastructure"
    assert classify_error_kind(ImportError("no mod")) == "infrastructure"
    assert classify_error_kind(RuntimeError("agent logic")) == "agent"
    assert classify_error_kind(AssertionError("bad tool")) == "agent"


def test_run_trial_classifies_timeout_and_provider_unavailable_as_infra_even_without_spec():
    timeout_case = _case(assertion_spec=None)
    t_res = run_trial(timeout_case, 0, model="model-timeout")
    assert t_res.passed is False
    assert t_res.error_kind == "infrastructure"
    assert "TimeoutError" in t_res.error

    unavail_case = _case(assertion_spec={"no_exception": True})
    u_res = run_trial(unavail_case, 0, model="model-unavailable")
    assert u_res.passed is False
    assert u_res.error_kind == "infrastructure"
    assert "ProviderUnavailableError" in u_res.error

    agent_err_case = _case(assertion_spec={"no_exception": True})
    a_res = run_trial(agent_err_case, 0, model="model-bad-agent")
    assert a_res.passed is False
    assert a_res.error_kind == "agent"


def test_run_trial_timeout_s_triggers_infra_error():
    slow_case = _case(entrypoint="_ensemble_fixture:slow_agent", assertion_spec=None)
    res = run_trial(slow_case, 0, timeout_s=0.02)
    assert res.passed is False
    assert res.error_kind == "infrastructure"
    assert "timed out" in res.error


def test_model_override_mode_overrides_openai_and_anthropic_and_restores(monkeypatch):
    monkeypatch.delenv("AGENTREPLAY_MODEL", raising=False)
    seen_openai = []
    seen_anthropic = []

    from openai.resources.chat import completions as openai_completions
    from anthropic.resources import messages as anthropic_messages

    def fake_openai_create(self, *args, **kwargs):
        seen_openai.append(kwargs.get("model"))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=SimpleNamespace(prompt_tokens=100_000, completion_tokens=100_000),
        )

    def fake_anthropic_create(self, *args, **kwargs):
        seen_anthropic.append(kwargs.get("model"))
        return SimpleNamespace(
            content=[SimpleNamespace(text="ok")],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    monkeypatch.setattr(openai_completions.Completions, "create", fake_openai_create)
    monkeypatch.setattr(anthropic_messages.Messages, "create", fake_anthropic_create)

    oa_case = _case(entrypoint="_ensemble_fixture:openai_agent")
    oa_res = run_case(oa_case, trials=1, model="muse-spark-1.3")
    assert oa_res.passes == 1
    assert oa_res.llm_calls == 1
    assert oa_res.cost_usd == pytest.approx(0.55)
    assert seen_openai == ["muse-spark-1.3"]
    assert openai_completions.Completions.create is fake_openai_create

    an_case = _case(
        entrypoint="_ensemble_fixture:anthropic_agent",
        assertion_spec={"output_checks": [{"path": "answer", "op": "eq", "value": "ok"}]},
    )
    an_res = run_case(an_case, trials=1, model="claude-haiku-4-5")
    assert an_res.passes == 1
    assert seen_anthropic == ["claude-haiku-4-5"]
    assert anthropic_messages.Messages.create is fake_anthropic_create
    assert "AGENTREPLAY_MODEL" not in __import__("os").environ


def test_run_gate_single_model_preserves_legacy_call_shape_and_zero_extra_calls(monkeypatch):
    seen_calls = []

    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [_case()])
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    def fake_run_case(case, trials=3):
        seen_calls.append((case.case_id, trials))
        return CaseRunResult(
            case_id=case.case_id,
            title=case.title,
            priority=case.priority,
            trials=trials,
            passes=trials,
        )

    monkeypatch.setattr(ci_module, "run_case", fake_run_case)

    outcome = run_gate(endpoint="http://x", api_key="k", trials=2)
    assert seen_calls == [("case-1", 2)]
    assert outcome.report.overall is Verdict.PASS
    assert outcome.ensemble_results == []
    assert outcome.cost_summary is None


def test_run_gate_ensemble_end_to_end_fragile_case(monkeypatch):
    reported = []
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [_case()])
    monkeypatch.setattr(
        ci_module,
        "report_result",
        lambda result, **kw: reported.append((result.case_id, result.model, kw["verdict"])),
    )

    outcome = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        models="model-a,model-b",
    )
    assert outcome.report.overall is Verdict.FRAGILE
    assert outcome.report.blocking is False
    assert len(outcome.case_results) == 1
    assert outcome.case_results[0].model == "model-a"
    assert outcome.case_results[0].passes == 2
    assert reported == [("case-1", "model-a", "fragile")]

    md = render_markdown_report(outcome)
    assert "`fragile`" in md
    assert "Cross-model breakdown" in md
    assert "model-a" in md
    assert "model-b" in md
    assert "`pass`" not in md
    assert "`fail`" not in md


def test_run_gate_cost_guard_max_calls_prioritizes_primary_model_and_p0(monkeypatch):
    cases = [
        _case(case_id="c-p1", priority="P1", title="P1 case"),
        _case(case_id="c-p0", priority="P0", title="P0 case"),
    ]
    executed = []
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: cases)
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    def fake_run_case(case, trials=3, model=None):
        executed.append((case.case_id, model))
        return _model_result(case.case_id, model, priority=case.priority, trials=trials, passes=trials)

    monkeypatch.setattr(ci_module, "run_case", fake_run_case)

    outcome = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        models=["model-a", "model-b"],
        max_calls=6,
    )
    assert executed == [
        ("c-p0", "model-a"),
        ("c-p1", "model-a"),
        ("c-p0", "model-b"),
    ]
    assert outcome.cost_summary.calls_used == 6
    assert outcome.cost_summary.skipped_executions == 1
    by_id = {cv.case_id: cv for cv in outcome.report.case_verdicts}
    assert by_id["c-p0"].verdict is Verdict.PASS
    assert by_id["c-p1"].verdict is Verdict.INSUFFICIENT_EVIDENCE
    assert by_id["c-p1"].model_outcomes["model-b"].skipped_reason == "max_calls_reached"


def test_run_gate_cost_guard_max_budget_stops_further_calls(monkeypatch):
    cases = [_case(case_id="c1", priority="P0"), _case(case_id="c2", priority="P0")]
    executed = []
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: cases)
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    def fake_run_case(case, trials=3, model=None):
        executed.append((case.case_id, model))
        return _model_result(
            case.case_id, model, priority=case.priority, trials=trials, passes=trials, cost_usd=0.6
        )

    monkeypatch.setattr(ci_module, "run_case", fake_run_case)

    outcome = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=1,
        models=["model-a", "model-b"],
        max_budget_usd=1.0,
    )
    assert executed == [("c1", "model-a"), ("c2", "model-a")]
    assert outcome.cost_summary.cost_usd == pytest.approx(1.2)
    assert outcome.cost_summary.skipped_executions == 2
    assert outcome.report.overall is Verdict.INSUFFICIENT_EVIDENCE


def test_run_gate_cache_reuses_unchanged_cases_and_invalidates_on_change(monkeypatch, tmp_path: Path):
    calls = []
    current_cases = [_case(case_id="c1", priority="P0")]
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: current_cases)
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    def fake_run_case(case, trials=3, model=None):
        calls.append((case.case_id, model))
        passes = trials if model == "model-a" else 0
        return _model_result(case.case_id, model, priority=case.priority, trials=trials, passes=passes, cost_usd=0.5)

    monkeypatch.setattr(ci_module, "run_case", fake_run_case)

    first = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        agent_version="sha-1",
        models=["model-a", "model-b"],
        cache_dir=tmp_path,
    )
    assert len(calls) == 2
    assert first.cost_summary.cache_hits == 0
    assert first.cost_summary.cache_misses == 2
    assert first.report.overall is Verdict.FRAGILE

    second = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        agent_version="sha-1",
        models=["model-a", "model-b"],
        cache_dir=tmp_path,
    )
    assert len(calls) == 2
    assert second.cost_summary.cache_hits == 2
    assert second.cost_summary.calls_used == 0
    assert second.cost_summary.cost_usd == 0.0
    assert second.report.overall is Verdict.FRAGILE

    third = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        agent_version="sha-2",
        models=["model-a", "model-b"],
        cache_dir=tmp_path,
    )
    assert len(calls) == 4
    assert third.cost_summary.cache_hits == 0


def test_ensemble_cache_never_caches_infrastructure_errors(tmp_path: Path):
    cache = EnsembleCache(tmp_path)
    case = _case()
    err_result = _model_result("case-1", "model-b", trials=2, passes=0, infra_errors=2)
    cache.put(case, err_result, model="model-b", trials=2, agent_version="sha-1")
    assert cache.get(case, model="model-b", trials=2, agent_version="sha-1") is None

    key = case_cache_key(case, model="model-b", trials=2, agent_version="sha-1")
    (tmp_path / f"{key}.json").write_text("{not-json", encoding="utf-8")
    assert cache.get(case, model="model-b", trials=2, agent_version="sha-1") is None


def test_render_markdown_report_escapes_ensemble_table_cells():
    outcomes = {
        "model|a": _model_result("c1", "model|a", trials=2, passes=2),
        "model\nb": _model_result("c1", "model\nb", trials=2, passes=0),
    }
    report = evaluate_ensemble_gate(
        list(outcomes.values()),
        models=["model|a", "model\nb"],
    )
    outcome = GateRunOutcome(
        case_results=[],
        report=report,
        report_errors=[],
        cost_summary=CostGuardSummary(calls_used=4, max_calls=10, cache_hits=1),
    )
    md = render_markdown_report(outcome)
    assert r"model\|a" in md
    assert "model b" in md
    assert "Cost guard: calls: 4/10 | cache hits: 1" in md


def test_cli_ci_gate_ensemble_exit_codes_and_flags(monkeypatch, capsys):
    captured = {}

    def fake_run_gate(**kwargs):
        captured.update(kwargs)
        cv = CaseVerdict(
            case_id="c1",
            title="t1",
            priority="P0",
            trials=2,
            passes=2,
            pass_rate=1.0,
            verdict=Verdict.FRAGILE,
            reason="passed on m1 (2/2); diverged on m2 (0/2)",
            fragile=True,
        )
        return GateRunOutcome(
            case_results=[],
            report=GateReport(
                case_verdicts=[cv],
                overall=Verdict.FRAGILE,
                models=["m1", "m2"],
                current_model="m1",
                fail_on_fragile=bool(kwargs.get("fail_on_fragile")),
            ),
            report_errors=[],
        )

    monkeypatch.setattr(cli, "run_gate", fake_run_gate)

    code = cli.main(
        [
            "ci",
            "gate",
            "--api-key",
            "k",
            "--trials",
            "2",
            "--models",
            "m1,m2",
            "--current-model",
            "m1",
            "--max-calls",
            "10",
            "--max-budget",
            "2.5",
            "--cache-dir",
            ".cache",
        ]
    )
    assert code == 0
    assert captured["models"] == "m1,m2"
    assert captured["current_model"] == "m1"
    assert captured["max_calls"] == 10
    assert captured["max_budget_usd"] == 2.5
    assert captured["cache_dir"] == ".cache"
    assert "`fragile`" in capsys.readouterr().out

    code_blocking = cli.main(
        ["ci", "gate", "--api-key", "k", "--models", "m1,m2", "--fail-on-fragile"]
    )
    assert code_blocking == 1


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--max-calls", "-1"],
        ["--max-budget", "-0.5"],
    ],
)
def test_cli_ci_gate_rejects_negative_cost_guard(monkeypatch, capsys, bad_args):
    monkeypatch.setattr(cli, "run_gate", lambda **kw: (_ for _ in ()).throw(AssertionError("should not run")))
    code = cli.main(["ci", "gate", "--api-key", "k", *bad_args])
    assert code == 1
    assert "non-negative" in capsys.readouterr().err


def test_run_gate_single_entry_models_preserves_non_ensemble_report(monkeypatch):
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [_case()])
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    outcome = run_gate(endpoint="http://x", api_key="k", trials=2, models="model-a")
    assert outcome.report.overall is Verdict.PASS
    assert outcome.report.blocking is False
    md = render_markdown_report(outcome)
    assert "Cross-model breakdown" not in md


def test_run_gate_current_model_scheduled_first_even_when_listed_second(monkeypatch):
    executed = []
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [_case()])
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    def fake_run_case(case, trials=3, model=None):
        executed.append(model)
        return _model_result(case.case_id, model, priority=case.priority, trials=trials, passes=trials)

    monkeypatch.setattr(ci_module, "run_case", fake_run_case)

    outcome = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=2,
        models="model-b,model-a",
        current_model="model-a",
        max_calls=2,
    )
    assert executed == ["model-a"]
    assert outcome.report.overall is Verdict.INSUFFICIENT_EVIDENCE
    assert outcome.case_results[0].model == "model-a"


def test_run_gate_timeout_end_to_end_does_not_cache_errored_model(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [_case()])
    monkeypatch.setattr(ci_module, "report_result", lambda result, **kw: None)

    outcome = run_gate(
        endpoint="http://x",
        api_key="k",
        trials=1,
        agent_version="sha-t",
        models="model-a,model-timeout",
        cache_dir=tmp_path,
    )
    assert outcome.report.overall is Verdict.INSUFFICIENT_EVIDENCE
    assert outcome.report.blocking is False
    cache = EnsembleCache(tmp_path)
    case = _case()
    assert cache.get(case, model="model-a", trials=1, agent_version="sha-t") is not None
    assert cache.get(case, model="model-timeout", trials=1, agent_version="sha-t") is None


def test_run_gate_ensemble_with_no_active_cases(monkeypatch):
    monkeypatch.setattr(ci_module, "fetch_active_cases", lambda **kw: [])
    outcome = run_gate(endpoint="http://x", api_key="k", trials=2, models="model-a,model-b")
    assert outcome.report.overall is Verdict.PASS
    md = render_markdown_report(outcome)
    assert "no active regression cases" in md
