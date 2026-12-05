"""Strict request matching for replay (issue #29)."""

import pytest

from agentreplay.fingerprint import compute_fingerprint
from agentreplay.patching.common import build_request_payload
from agentreplay.replay.client import _resolve_or_raise
from agentreplay.replay.exceptions import ReplayDivergence
from agentreplay.replay.store import RecordedRun

SITE = "anthropic.messages.create"


def _kwargs(text):
    return {
        "model": "test-model",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": text}],
    }


def _span(span_id, text, started_at, output):
    payload = build_request_payload(_kwargs(text))
    return {
        "id": span_id,
        "name": SITE,
        "type": "llm",
        "started_at": started_at,
        "fingerprint": compute_fingerprint(payload),
        "input": payload,
        "output": output,
    }


def _spans():
    return [
        _span("s1", "first question", "2026-01-01T00:00:01", {"text": "A"}),
        _span("s2", "second question", "2026-01-01T00:00:02", {"text": "B"}),
    ]


def test_exact_match_in_default_mode():
    run = RecordedRun(_spans())
    payload = build_request_payload(_kwargs("second question"))
    call = run.resolve(SITE, payload)
    assert call.span_id == "s2"


def test_exact_match_in_strict_mode():
    run = RecordedRun(_spans(), strict=True)
    payload = build_request_payload(_kwargs("second question"))
    call = run.resolve(SITE, payload)
    assert call.span_id == "s2"


def test_default_falls_back_to_next_call_on_changed_request():
    run = RecordedRun(_spans())
    payload = build_request_payload(_kwargs("something totally different"))
    call = run.resolve(SITE, payload)
    assert call is not None
    assert call.span_id == "s1"  # old behaviour: next unconsumed call


def test_strict_returns_none_on_changed_request():
    run = RecordedRun(_spans(), strict=True)
    payload = build_request_payload(_kwargs("something totally different"))
    assert run.resolve(SITE, payload) is None
    assert run.consumed_count() == 0  # nothing was silently consumed


def test_strict_changed_input_raises_divergence_with_expected_request():
    run = RecordedRun(_spans(), strict=True)
    with pytest.raises(ReplayDivergence):
        _resolve_or_raise(run, SITE, _kwargs("something totally different"))
    expected = run.next_request(SITE)
    assert expected == build_request_payload(_kwargs("first question"))


def test_strict_still_serves_exact_matches_out_of_order():
    run = RecordedRun(_spans(), strict=True)
    p2 = build_request_payload(_kwargs("second question"))
    p1 = build_request_payload(_kwargs("first question"))
    assert run.resolve(SITE, p2).span_id == "s2"
    assert run.resolve(SITE, p1).span_id == "s1"