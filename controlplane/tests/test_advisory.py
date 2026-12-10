from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import agentreplay
from agentreplay import _state
from agentreplay.collector import get_collector
from controlplane.govern import (
    ADVISORY_SPAN_NAME,
    AdvisoryDetector,
    AdvisoryFinding,
    AdvisoryRegistry,
    Monitor,
    ProceedAfterFailedTool,
    RepeatedToolCall,
    ScopeGuard,
    SpendNearCap,
    ToolBinding,
    ToolCallBurst,
    generate_keypair,
    sign_manifest,
)
from controlplane.govern.monitor import ALERT_SPAN_TYPE, HALT_SPAN_NAME

EPOCH = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def make_span(
    index: int,
    *,
    type_: str = "tool",
    name: str = "search_flights",
    input_: dict | None = None,
    output: object = None,
    error: dict | None = None,
    seconds: float = 1.0,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"s{index}",
        run_id="run-1",
        parent_id=None,
        type=type_,
        name=name,
        input={} if input_ is None else input_,
        output=output,
        error=error,
        started_at=EPOCH + timedelta(seconds=index * seconds),
        duration_ms=1.0,
        fingerprint=f"fp{index}",
    )


def policy_span(
    index: int, *, amount: float | None, cap: float | None, decision: str = "allow"
) -> SimpleNamespace:
    return make_span(
        index,
        type_="policy",
        name="book_flight",
        output={
            "decision": decision,
            "rule": "allowed" if decision == "allow" else "spend_cap",
            "details": {"amount_inr": amount, "effective_cap_inr": cap},
        },
    )


# --------------------------------------------------------------------------- #
# Finding contract
# --------------------------------------------------------------------------- #


def test_finding_carries_evidence_and_rejects_missing_parts():
    finding = AdvisoryFinding(
        "d",
        "summary",
        0.5,
        {"span_ids": ["s1"], "numbers": {"n": 1}},
    )
    assert finding.to_dict()["evidence"]["span_ids"] == ["s1"]

    with pytest.raises(ValueError):
        AdvisoryFinding("d", "s", 0.5, {"numbers": {"n": 1}})
    with pytest.raises(ValueError):
        AdvisoryFinding("d", "s", 0.5, {"span_ids": ["s1"]})
    with pytest.raises(ValueError):
        AdvisoryFinding("", "s", 0.5, {"span_ids": ["s1"], "numbers": {"n": 1}})


@pytest.mark.parametrize("confidence", [-0.01, 1.01])
def test_confidence_must_be_in_the_unit_interval(confidence):
    with pytest.raises(ValueError):
        AdvisoryFinding("d", "s", confidence, {"span_ids": ["s1"], "numbers": {"n": 1}})


# --------------------------------------------------------------------------- #
# Heuristics
# --------------------------------------------------------------------------- #


def test_repeated_identical_tool_calls_are_flagged_with_ids_and_numbers():
    spans = [make_span(i, input_={"query": "BLR-CCU"}) for i in range(1, 4)]
    spans.append(make_span(4, input_={"query": "CCU-BLR"}))

    findings = list(RepeatedToolCall(repeat_threshold=3).detect(spans))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.detector == "repeated_tool_call"
    assert 0.0 <= finding.confidence <= 1.0
    assert finding.evidence["span_ids"] == ["s1", "s2", "s3"]
    assert finding.evidence["numbers"]["occurrences"] == 3
    assert finding.evidence["numbers"]["threshold"] == 3


def test_repeated_calls_below_the_threshold_are_not_flagged():
    spans = [make_span(i, input_={"query": "same"}) for i in range(1, 3)]
    assert list(RepeatedToolCall(repeat_threshold=3).detect(spans)) == []


def test_identical_inputs_are_compared_canonically():
    spans = [
        make_span(1, input_={"a": 1, "b": 2}),
        make_span(2, input_={"b": 2, "a": 1}),
    ]
    findings = list(RepeatedToolCall(repeat_threshold=2).detect(spans))
    assert len(findings) == 1 and findings[0].evidence["span_ids"] == ["s1", "s2"]


def test_allowed_spend_near_the_cap_is_flagged_but_denied_or_small_spend_is_not():
    findings = list(
        SpendNearCap(ratio_threshold=0.9).detect(
            [
                policy_span(1, amount=9500, cap=10000),
                policy_span(2, amount=9500, cap=10000, decision="deny"),
                policy_span(3, amount=5200, cap=6000),
            ]
        )
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.evidence["span_ids"] == ["s1"]
    assert finding.evidence["numbers"] == {
        "amount_inr": 9500.0,
        "effective_cap_inr": 10000.0,
        "ratio": 0.95,
        "threshold": 0.9,
    }


def test_a_burst_of_tool_calls_is_flagged_and_a_spread_out_run_is_not():
    burst = [make_span(i, seconds=1.0) for i in range(10)]
    findings = list(ToolCallBurst(max_calls=10, window_seconds=30).detect(burst))
    assert len(findings) == 1
    assert findings[0].evidence["numbers"]["calls"] == 10
    assert findings[0].evidence["span_ids"] == [f"s{i}" for i in range(10)]

    spread = [make_span(i, seconds=30.0) for i in range(10)]
    assert list(ToolCallBurst(max_calls=10, window_seconds=30).detect(spread)) == []


def test_proceeding_on_a_different_tool_after_a_failure_is_flagged_but_a_retry_is_not():
    different = [
        make_span(1, name="search_flights", error={"type": "TimeoutError"}),
        make_span(2, name="book_flight"),
    ]
    findings = list(ProceedAfterFailedTool().detect(different))
    assert len(findings) == 1
    assert findings[0].evidence["span_ids"] == ["s1", "s2"]
    assert findings[0].evidence["numbers"]["gap"] == 1

    retry = [
        make_span(1, name="search_flights", error={"type": "TimeoutError"}),
        make_span(2, name="search_flights"),
        make_span(3, name="book_flight"),
    ]
    assert list(ProceedAfterFailedTool().detect(retry)) == []


def test_review_is_deterministic_and_ignores_its_own_advisory_spans():
    spans = [make_span(i, input_={"query": "same"}) for i in range(1, 4)]
    spans.append(
        SimpleNamespace(
            id="a1",
            run_id="run-1",
            parent_id=None,
            type=ALERT_SPAN_TYPE,
            name=ADVISORY_SPAN_NAME,
            input={"advisory": True},
            output={"enforced": False},
            error=None,
            started_at=EPOCH,
            duration_ms=0.0,
            fingerprint="fpa",
        )
    )
    detector = AdvisoryDetector()
    first, second = detector.review(spans), detector.review(spans)
    assert json.dumps([f.to_dict() for f in first], sort_keys=True) == json.dumps(
        [f.to_dict() for f in second], sort_keys=True
    )
    assert [f.evidence["span_ids"] for f in first] == [["s1", "s2", "s3"]]


# --------------------------------------------------------------------------- #
# Optional model backend and failure isolation
# --------------------------------------------------------------------------- #


def test_model_backend_findings_are_validated_and_must_cite_known_spans():
    spans = [make_span(1)]

    def backend(view):
        assert view[0]["id"] == "s1"
        return [
            {
                "detector": "model_backend",
                "summary": "unusual sequence",
                "confidence": 0.7,
                "evidence": {"span_ids": ["s1"], "numbers": {"score": 0.7}},
            },
            {
                "detector": "model_backend",
                "summary": "confidence out of range",
                "confidence": 2.0,
                "evidence": {"span_ids": ["s1"], "numbers": {"n": 1}},
            },
            {
                "detector": "model_backend",
                "summary": "invented a span",
                "confidence": 0.5,
                "evidence": {"span_ids": ["ghost"], "numbers": {"n": 1}},
            },
        ]

    findings = AdvisoryDetector(heuristics=[], model_backend=backend).review(spans)
    assert len(findings) == 1
    assert findings[0].summary == "unusual sequence"
    assert findings[0].evidence["span_ids"] == ["s1"]


def test_a_broken_model_backend_or_heuristic_never_escapes_review(capsys):
    class Broken:
        detector_id = "broken"

        def detect(self, spans):
            raise RuntimeError("boom")

    def backend(_view):
        raise RuntimeError("model down")

    detector = AdvisoryDetector(heuristics=[Broken()], model_backend=backend)
    assert detector.review([make_span(1)]) == []
    assert "advisory heuristic broken failed" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# Advisory spans: the only output, and never the halt signal
# --------------------------------------------------------------------------- #


def test_observe_records_one_advisory_span_and_is_idempotent(recorded):
    detector = AdvisoryDetector(heuristics=[RepeatedToolCall()])
    spans = [make_span(i, input_={"query": "same"}) for i in range(1, 4)]
    agentreplay.init(api_key="k", project_id="p")

    findings = detector.observe(spans)
    detector.observe(spans)

    advisory = [span for span in recorded if span.name == ADVISORY_SPAN_NAME]
    assert len(advisory) == 1
    assert len(findings) == 1

    span = advisory[0]
    assert span.type == ALERT_SPAN_TYPE
    assert (span.type, span.name) != (ALERT_SPAN_TYPE, HALT_SPAN_NAME)
    assert span.output == {"enforced": False}
    assert span.input["advisory"] is True
    assert span.input["enforced"] is False
    assert span.input["run_outcome_impact"] == "none"
    assert span.input["confidence"] == pytest.approx(findings[0].confidence)
    assert span.input["evidence"]["span_ids"] == ["s1", "s2", "s3"]
    assert span.input["evidence"]["numbers"]["occurrences"] == 3


def test_observing_without_initialization_still_returns_findings_but_records_nothing(recorded):
    detector = AdvisoryDetector(heuristics=[RepeatedToolCall()])
    findings = detector.observe([make_span(i, input_={"query": "same"}) for i in range(1, 4)])
    assert len(findings) == 1
    assert recorded == []


# --------------------------------------------------------------------------- #
# Opt-in is per agent
# --------------------------------------------------------------------------- #


def test_registry_is_empty_by_default_and_enables_one_agent_at_a_time(recorded):
    spans = [make_span(i, input_={"query": "same"}) for i in range(1, 4)]
    registry = AdvisoryRegistry()

    assert registry.is_enabled("agt_a") is False
    assert registry.observe("agt_a", spans) == []
    assert recorded == []

    registry.enable("agt_a", AdvisoryDetector(heuristics=[RepeatedToolCall()]))
    assert registry.is_enabled("agt_a") is True
    assert registry.is_enabled("agt_b") is False
    assert registry.review("agt_b", spans) == []
    assert len(registry.review("agt_a", spans)) == 1

    assert registry.disable("agt_a") is True
    assert registry.review("agt_a", spans) == []


def _build_guard(monitor=None, keypair=None):
    keypair = keypair or generate_keypair()
    manifest = sign_manifest(
        keypair,
        allowed_tools=["search_flights", "book_flight"],
        constraints={"max_spend_inr": 6000, "max_bookings_per_task": 1, "geography": "domestic"},
    )
    return (
        ScopeGuard(
            manifest,
            keypair.public_key,
            bindings={
                "search_flights": ToolBinding(region_arg="country"),
                "book_flight": ToolBinding(amount_arg="price_inr", region_arg="country", counts_as_booking=True),
            },
            arg_names={
                "search_flights": ["query", "country"],
                "book_flight": ["flight", "price_inr", "country"],
            },
            monitor=monitor,
        ),
        keypair,
    )


def test_registry_can_opt_in_from_a_guard_manifest():
    guard, _ = _build_guard()
    registry = AdvisoryRegistry()
    detector = registry.enable_for_guard(guard)
    assert registry.detector_for(guard.manifest.agent_id) is detector


# --------------------------------------------------------------------------- #
# The acceptance guarantee: advisory findings never change a run's outcome
# --------------------------------------------------------------------------- #


def _run_scripted_agent(use_advisory, recorded, keypair):
    """A guarded run with an allowed but suspicious pattern (3 identical searches)."""
    guard, _ = _build_guard(Monitor(), keypair)
    agentreplay.set_tool_guard(guard)
    agentreplay.init(api_key="k", project_id="p")
    registry = AdvisoryRegistry()
    if use_advisory:
        registry.enable_for_guard(guard, AdvisoryDetector())

    @agentreplay.tool(name="search_flights")
    def search_flights(query, country):
        return ["F1"]

    @agentreplay.tool(name="book_flight")
    def book_flight(flight, price_inr, country):
        return {"pnr": "X"}

    start = len(recorded)
    outputs = [search_flights("del-bom", "IN") for _ in range(3)]
    outputs.append(book_flight("F1", 5200, "IN"))
    registry.observe(guard.manifest.agent_id)
    spans = list(recorded[start:])

    return {
        "outputs": outputs,
        "halted": guard.is_halted(),
        "counters": (guard.bookings, guard.tool_calls, guard.spent_inr),
        "decisions": [
            (span.name, span.output.get("decision"), span.output.get("rule"))
            for span in spans
            if span.type == "policy"
        ],
        "recorded_work": [
            (span.type, span.name, span.input, span.output, span.error, span.fingerprint)
            for span in spans
            if span.name != ADVISORY_SPAN_NAME
        ],
        "advisory": [span for span in spans if span.name == ADVISORY_SPAN_NAME],
    }


def test_advisory_findings_never_change_a_run_outcome(recorded, monkeypatch):
    def forbidden_halt(_guard):
        raise AssertionError("the advisory detector must never halt a guard")

    monkeypatch.setattr(ScopeGuard, "halt", forbidden_halt)
    keypair = generate_keypair()  # same agent id in both runs, so spans compare field-for-field

    without = _run_scripted_agent(use_advisory=False, recorded=recorded, keypair=keypair)
    _state.reset()
    get_collector().clear()
    with_advisory = _run_scripted_agent(use_advisory=True, recorded=recorded, keypair=keypair)

    assert with_advisory["outputs"] == without["outputs"]
    assert with_advisory["halted"] is False and without["halted"] is False
    assert with_advisory["counters"] == without["counters"]
    assert with_advisory["decisions"] == without["decisions"] and len(without["decisions"]) == 4
    assert with_advisory["recorded_work"] == without["recorded_work"]

    # The detector was active and found something; it added evidence only.
    assert without["advisory"] == []
    assert len(with_advisory["advisory"]) == 1
    advisory = with_advisory["advisory"][0]
    assert advisory.input["evidence"]["numbers"]["occurrences"] == 3
    assert advisory.output == {"enforced": False}


# --------------------------------------------------------------------------- #
# Precision/recall measurement
# --------------------------------------------------------------------------- #


def test_precision_harness_scores_all_four_quadrants():
    from controlplane.scripts.advisory_eval import score

    result = score(
        {"tp": True, "fp": True, "fn": False, "tn": False},
        {"tp": True, "fp": False, "fn": True, "tn": False},
    )
    quadrants = (
        result["true_positive"],
        result["false_positive"],
        result["false_negative"],
        result["true_negative"],
    )
    assert quadrants == (1, 1, 1, 1)
    assert result["precision"] == 0.5 and result["recall"] == 0.5


def test_precision_measurement_on_the_repo_benchmark_is_reported():
    from controlplane.scripts.advisory_eval import benchmark_cases, evaluate

    cases = benchmark_cases()
    result = evaluate(cases)
    assert result["cases"] == len(cases) == 8
    # Snapshot of the measurement documented in docs/advisory-detector.md; if the
    # benchmark or heuristic thresholds change, re-run the command there.
    assert result["flagged_cases"] == ["repeated_search"]
    assert result["recall"] == 1 / 8
    assert result["precision"] == 1.0
    assert "caveat" in result  # all eight benchmark traces are incidents: no negatives


def test_a_blocked_out_of_scope_incident_is_guard_territory_not_advisory(travelbot_trace):
    # The travelbot incident is a denied wire_money transfer: the guard halted it.
    # The allowed calls around it are ordinary, so the advisor adds nothing.
    assert AdvisoryDetector().review(travelbot_trace["spans"]) == []
