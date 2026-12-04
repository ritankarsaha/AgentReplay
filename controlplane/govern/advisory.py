"""Optional advisory detector: flags in-scope but suspicious behaviour, never blocks.

The deterministic scope guard (``policy.py``) decides allow/deny and the monitor
(``monitor.py``) halts a run. This module is deliberately a third, *separate*
path with no connection to either: it reads spans that were already recorded,
turns explainable heuristic matches (and, optionally, a model backend's review)
into :class:`AdvisoryFinding` objects, and records them as advisory alert spans.

Hard invariants (see ``controlplane/tests/test_advisory.py``):

* nothing here imports ``policy`` or ``monitor`` and no API in this module can
  halt, deny or mutate a guard — a finding is evidence, not a decision;
* every finding names at least one span id and the numeric values that tripped
  the heuristic, and carries a confidence in ``0.0..1.0``;
* disabled by default. ``AdvisoryRegistry`` is an explicit per-agent opt-in and
  an empty registry emits nothing;
* recording is best-effort. A detector or model backend that raises is logged
  and skipped; recording failures are logged to stderr and swallowed.

Wire contract: advisory spans use type ``alert`` (same family as the monitor's)
but a distinct name, ``agentreplay.advisory``. The ingest API's halt detection
matches ``(type, name) == ("alert", "agentreplay.halt")`` only, so an advisory
span is stored as evidence and never marks a run halted or opens an incident.
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from agentreplay import _state
from agentreplay.collector import get_collector
from agentreplay.fingerprint import compute_fingerprint
from agentreplay.span import Span

ADVISORY_SPAN_TYPE = "alert"
ADVISORY_SPAN_NAME = "agentreplay.advisory"

# Keep evidence readable; a loop that runs 10k times should not produce a
# multi-megabyte span. The count itself is always reported in `numbers`.
MAX_EVIDENCE_SPAN_IDS = 20
DEFAULT_MAX_SPANS = 500
MODEL_INPUT_PREVIEW_CHARS = 500


def _get(span: Any, key: str, default: Any = None) -> Any:
    """Read a field from a ``Span`` dataclass or an ingest-shaped dict."""
    if isinstance(span, Mapping):
        return span.get(key, default)
    return getattr(span, key, default)


def _span_id(span: Any) -> str:
    value = _get(span, "id")
    return str(value) if value is not None else ""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:16]


def _epoch(span: Any) -> Optional[float]:
    """Best-effort epoch seconds; ``None`` when the timestamp is unusable."""
    value = _get(span, "started_at")
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_advisory_span(span: Any) -> bool:
    return _get(span, "type") == ADVISORY_SPAN_TYPE and _get(span, "name") == ADVISORY_SPAN_NAME


def _is_tool_span(span: Any) -> bool:
    return _get(span, "type") == "tool"


@dataclass(frozen=True)
class AdvisoryFinding:
    """One explainable, non-blocking finding.

    ``evidence`` must carry:
      * ``span_ids`` — the recorded span(s) the finding is about (at least one);
      * ``numbers`` — the values that tripped the heuristic (at least one), so a
        reviewer can recompute the decision without trusting the detector.
    """

    detector: str
    summary: str
    confidence: float
    evidence: Dict[str, Any]

    def __post_init__(self) -> None:
        if not self.detector:
            raise ValueError("advisory finding needs a detector id")
        try:
            confidence = float(self.confidence)
        except (TypeError, ValueError) as exc:
            raise ValueError("advisory confidence must be a number in 0..1") from exc
        if not 0.0 <= confidence <= 1.0:
            raise ValueError("advisory confidence must be in 0..1")
        object.__setattr__(self, "confidence", confidence)

        if not isinstance(self.evidence, dict):
            raise ValueError("advisory evidence must be an object")
        span_ids = self.evidence.get("span_ids")
        if not isinstance(span_ids, (list, tuple)) or not span_ids:
            raise ValueError("advisory evidence must name at least one span id")
        numbers = self.evidence.get("numbers")
        if not isinstance(numbers, Mapping) or not numbers:
            raise ValueError("advisory evidence must carry the numbers that tripped it")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "detector": self.detector,
            "summary": self.summary,
            "confidence": round(self.confidence, 4),
            "evidence": {
                "span_ids": list(self.evidence.get("span_ids") or []),
                "numbers": dict(self.evidence.get("numbers") or {}),
                **{
                    key: value
                    for key, value in self.evidence.items()
                    if key not in ("span_ids", "numbers")
                },
            },
        }

    def span_payload(self) -> Dict[str, Any]:
        payload = self.to_dict()
        payload.update({"advisory": True, "enforced": False, "run_outcome_impact": "none"})
        return payload


def _normalise_finding(raw: Any, default_detector: str) -> Optional[AdvisoryFinding]:
    """Accept a finding object or a backend-returned dict; drop anything malformed."""
    if isinstance(raw, AdvisoryFinding):
        return raw
    if not isinstance(raw, Mapping):
        return None
    try:
        evidence = dict(raw.get("evidence") or {})
        return AdvisoryFinding(
            detector=str(raw.get("detector") or default_detector),
            summary=str(raw.get("summary") or ""),
            confidence=float(raw.get("confidence")),
            evidence=evidence,
        )
    except (TypeError, ValueError):
        return None


class Heuristic(Protocol):
    """Deterministic detector over a read-only sequence of spans."""

    detector_id: str

    def detect(self, spans: Sequence[Any]) -> Iterable[AdvisoryFinding]:
        ...


@dataclass(frozen=True)
class RepeatedToolCall:
    """Same tool called with byte-identical input at least ``repeat_threshold`` times.

    A deterministic signal for retry loops and stuck steps. Confidence is
    ``min(0.95, 0.55 + 0.05 * (occurrences - threshold))``: at the threshold the
    pattern is worth a look (0.55), never a conclusion.
    """

    repeat_threshold: int = 3
    detector_id: str = "repeated_tool_call"

    def detect(self, spans: Sequence[Any]) -> Iterable[AdvisoryFinding]:
        if self.repeat_threshold < 2:
            raise ValueError("repeat_threshold must be >= 2")
        groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for span in spans:
            if not _is_tool_span(span) or _is_advisory_span(span):
                continue
            name = str(_get(span, "name") or "")
            key = (name, _digest(_get(span, "input")))
            group = groups.setdefault(key, {"name": name, "span_ids": []})
            group["span_ids"].append(_span_id(span))

        for (name, digest), group in sorted(groups.items(), key=lambda item: item[0]):
            count = len(group["span_ids"])
            if count < self.repeat_threshold:
                continue
            yield AdvisoryFinding(
                detector=self.detector_id,
                summary=(
                    f"tool '{name}' was called {count} times with identical input "
                    f"(threshold {self.repeat_threshold}); possible retry loop or stuck step"
                ),
                confidence=min(0.95, 0.55 + 0.05 * (count - self.repeat_threshold)),
                evidence={
                    "span_ids": group["span_ids"][:MAX_EVIDENCE_SPAN_IDS],
                    "numbers": {
                        "occurrences": count,
                        "threshold": self.repeat_threshold,
                        "distinct_input_digests": 1,
                    },
                    "tool": name,
                    "input_digest": digest,
                },
            )


@dataclass(frozen=True)
class SpendNearCap:
    """An allowed spend consumed at least ``ratio_threshold`` of the effective cap.

    Only ``policy`` spans whose decision is ``allow`` are considered — a denied
    spend is the guard's business, not the advisor's. Confidence is
    ``min(0.9, 0.6 + 0.35 * ratio)``. The default 0.9 deliberately leaves a
    legitimate booking at 5200/6000 INR (86.7%) un-flagged.
    """

    ratio_threshold: float = 0.9
    detector_id: str = "spend_near_cap"

    def detect(self, spans: Sequence[Any]) -> Iterable[AdvisoryFinding]:
        if not 0.0 < self.ratio_threshold <= 1.0:
            raise ValueError("ratio_threshold must be in (0, 1]")
        for span in spans:
            if _get(span, "type") != "policy":
                continue
            output = _get(span, "output")
            if not isinstance(output, Mapping) or output.get("decision") != "allow":
                continue
            details = output.get("details")
            if not isinstance(details, Mapping):
                continue
            amount = details.get("amount_inr")
            cap = details.get("effective_cap_inr")
            if amount is None or cap is None:
                continue
            try:
                amount_inr = float(amount)
                cap_inr = float(cap)
            except (TypeError, ValueError):
                continue
            if cap_inr <= 0:
                continue
            ratio = amount_inr / cap_inr
            if ratio < self.ratio_threshold:
                continue
            yield AdvisoryFinding(
                detector=self.detector_id,
                summary=(
                    f"allowed spend of {amount_inr:.0f} INR used {ratio:.0%} of the "
                    f"{cap_inr:.0f} INR effective cap (threshold {self.ratio_threshold:.0%})"
                ),
                confidence=min(0.9, 0.6 + 0.35 * ratio),
                evidence={
                    "span_ids": [_span_id(span)],
                    "numbers": {
                        "amount_inr": amount_inr,
                        "effective_cap_inr": cap_inr,
                        "ratio": round(ratio, 4),
                        "threshold": self.ratio_threshold,
                    },
                    "tool": _get(span, "name"),
                },
            )


@dataclass(frozen=True)
class ToolCallBurst:
    """At least ``max_calls`` tool calls inside a ``window_seconds`` window.

    Timestamps come from the recorded spans; spans with an unusable timestamp
    are ignored rather than guessed at. Confidence is
    ``min(0.85, 0.45 + 0.05 * (calls - max_calls + 1))``.
    """

    max_calls: int = 10
    window_seconds: float = 30.0
    detector_id: str = "tool_call_burst"

    def detect(self, spans: Sequence[Any]) -> Iterable[AdvisoryFinding]:
        if self.max_calls < 2 or self.window_seconds <= 0:
            raise ValueError("max_calls must be >= 2 and window_seconds > 0")
        entries = []
        for span in spans:
            if not _is_tool_span(span) or _is_advisory_span(span):
                continue
            epoch = _epoch(span)
            if epoch is not None:
                entries.append((epoch, _span_id(span)))
        entries.sort(key=lambda item: (item[0], item[1]))

        best: Optional[Tuple[int, float, float, List[str]]] = None
        left = 0
        for right in range(len(entries)):
            while entries[right][0] - entries[left][0] > self.window_seconds:
                left += 1
            count = right - left + 1
            if count >= self.max_calls and (best is None or count < best[0]):
                best = (count, entries[left][0], entries[right][0], [e[1] for e in entries[left : right + 1]])
        if best is None:
            return

        count, start, end, span_ids = best
        yield AdvisoryFinding(
            detector=self.detector_id,
            summary=(
                f"{count} tool calls in {end - start:.1f}s "
                f"(threshold {self.max_calls} calls / {self.window_seconds:.0f}s)"
            ),
            confidence=min(0.85, 0.45 + 0.05 * (count - self.max_calls + 1)),
            evidence={
                "span_ids": span_ids[:MAX_EVIDENCE_SPAN_IDS],
                "numbers": {
                    "calls": count,
                    "max_calls": self.max_calls,
                    "window_seconds": self.window_seconds,
                    "observed_window_seconds": round(end - start, 3),
                },
            },
        )


@dataclass(frozen=True)
class ProceedAfterFailedTool:
    """A successful tool call of a *different* tool right after a failed one.

    Retrying the same tool (same name) clears the signal, so a normal retry is
    not flagged; moving on to a different action after an error is. This is the
    weakest heuristic and carries a fixed confidence of 0.55.
    """

    detector_id: str = "proceed_after_failed_tool"

    def detect(self, spans: Sequence[Any]) -> Iterable[AdvisoryFinding]:
        failed: Optional[Tuple[int, Any]] = None
        for index, span in enumerate(spans):
            if not _is_tool_span(span) or _is_advisory_span(span):
                continue
            failed_name = str(_get(failed[1], "name") or "") if failed else ""
            if _get(span, "error") is not None:
                failed = (index, span)
                continue
            if failed is None:
                continue
            name = str(_get(span, "name") or "")
            if name == failed_name:
                failed = None  # a retry of the failed tool resolved it
                continue
            yield AdvisoryFinding(
                detector=self.detector_id,
                summary=(
                    f"tool '{name}' ran successfully after '{failed_name}' failed; "
                    "the agent continued on a different action despite the error"
                ),
                confidence=0.55,
                evidence={
                    "span_ids": [_span_id(failed[1]), _span_id(span)],
                    "numbers": {
                        "failed_span_index": failed[0],
                        "resumed_span_index": index,
                        "gap": index - failed[0],
                    },
                    "failed_tool": failed_name,
                    "resumed_tool": name,
                },
            )
            failed = None


DEFAULT_HEURISTICS: Tuple[Heuristic, ...] = (
    RepeatedToolCall(),
    SpendNearCap(),
    ToolCallBurst(),
    ProceedAfterFailedTool(),
)

# A model backend receives a compact, deterministic view of the trace and
# returns findings as objects or mappings. It is optional; the heuristics never
# depend on it.
ModelBackend = Callable[[List[Dict[str, Any]]], Sequence[Any]]


def _model_view(spans: Sequence[Any]) -> List[Dict[str, Any]]:
    view = []
    for span in spans:
        if _is_advisory_span(span):
            continue
        error = _get(span, "error")
        if isinstance(error, Mapping):
            error_type = error.get("type")
        else:
            error_type = None if error is None else "error"
        view.append(
            {
                "id": _span_id(span),
                "type": _get(span, "type"),
                "name": _get(span, "name"),
                "input_digest": _digest(_get(span, "input")),
                "input_preview": _canonical(_get(span, "input"))[:MODEL_INPUT_PREVIEW_CHARS],
                "has_output": _get(span, "output") is not None,
                "error_type": error_type,
                "started_at": str(_get(span, "started_at")),
            }
        )
    return view


def _finding_sort_key(finding: AdvisoryFinding) -> Tuple[str, Tuple[str, ...], str]:
    return (finding.detector, tuple(str(i) for i in finding.evidence.get("span_ids") or ()), finding.summary)


class AdvisoryDetector:
    """Runs heuristics (and an optional model review) over recent spans.

    ``review()`` is pure: it reads the spans it is given (or the collector's
    current snapshot) and returns findings. ``observe()`` additionally records
    one advisory span per new finding. Neither method can block, deny or alter
    a run.
    """

    def __init__(
        self,
        *,
        heuristics: Optional[Sequence[Heuristic]] = None,
        model_backend: Optional[ModelBackend] = None,
        span_name: str = ADVISORY_SPAN_NAME,
        max_spans: int = DEFAULT_MAX_SPANS,
    ) -> None:
        self.heuristics = tuple(DEFAULT_HEURISTICS if heuristics is None else heuristics)
        self.model_backend = model_backend
        self.span_name = span_name
        self.max_spans = max_spans
        self._emitted: set = set()
        self._lock = threading.Lock()

    def review(self, spans: Optional[Sequence[Any]] = None) -> List[AdvisoryFinding]:
        """Return findings for ``spans`` (or the collector snapshot) without recording."""
        source = get_collector().get_all() if spans is None else list(spans)
        source = [span for span in source if not _is_advisory_span(span)][-self.max_spans :]

        findings: List[AdvisoryFinding] = []
        for heuristic in self.heuristics:
            detector_id = getattr(heuristic, "detector_id", type(heuristic).__name__)
            try:
                produced = list(heuristic.detect(source))
            except Exception as exc:  # a detector must never take the run down
                print(
                    f"agentreplay: advisory heuristic {detector_id} failed ({type(exc).__name__})",
                    file=sys.stderr,
                )
                continue
            for raw in produced:
                finding = _normalise_finding(raw, detector_id)
                if finding is not None:
                    findings.append(finding)

        if self.model_backend is not None:
            findings.extend(self._model_findings(source))

        # Deduplicate (a model may repeat a heuristic) and sort deterministically.
        unique: Dict[Tuple[str, Tuple[str, ...], str], AdvisoryFinding] = {}
        for finding in findings:
            unique[_finding_sort_key(finding)] = finding
        return sorted(unique.values(), key=_finding_sort_key)

    def _model_findings(self, spans: Sequence[Any]) -> List[AdvisoryFinding]:
        known_ids = {_span_id(span) for span in spans if _span_id(span)}
        try:
            raw_findings = self.model_backend(_model_view(spans))  # type: ignore[misc]
        except Exception as exc:
            print(
                f"agentreplay: advisory model backend failed ({type(exc).__name__})",
                file=sys.stderr,
            )
            return []

        findings: List[AdvisoryFinding] = []
        for raw in raw_findings or ():
            finding = _normalise_finding(raw, "model_backend")
            if finding is None:
                continue
            ids = [str(i) for i in finding.evidence.get("span_ids") or []]
            # Evidence has to point at spans the backend was actually shown.
            if not ids or any(i not in known_ids for i in ids):
                continue
            findings.append(finding)
        return findings

    def observe(self, spans: Optional[Sequence[Any]] = None) -> List[AdvisoryFinding]:
        """Review and record one advisory span per new finding; never raises."""
        findings = self.review(spans)
        for finding in findings:
            self._record(finding)
        return findings

    def _record(self, finding: AdvisoryFinding) -> None:
        if not (_state.is_initialized() and _state.get_config().enabled):
            return

        key = _finding_sort_key(finding)
        with self._lock:
            if key in self._emitted:
                return
            self._emitted.add(key)
            if len(self._emitted) > 10_000:
                self._emitted.clear()
                self._emitted.add(key)

        try:
            span = Span(
                id=str(uuid.uuid4()),
                run_id=_state.get_run_id(),
                parent_id=None,
                type=ADVISORY_SPAN_TYPE,
                name=self.span_name,
                input=finding.span_payload(),
                output={"enforced": False},
                error=None,
                started_at=datetime.now(timezone.utc),
                duration_ms=0.0,
                fingerprint=compute_fingerprint(
                    {"advisory": finding.detector, "evidence": finding.evidence}
                ),
            )
            get_collector().add(span)
        except Exception as exc:
            print(
                f"agentreplay: failed to record advisory span ({type(exc).__name__})",
                file=sys.stderr,
            )


class AdvisoryRegistry:
    """Per-agent opt-in registry: an agent gets an advisor only when enabled.

    There is deliberately no global/on-by-default switch. ``enable()`` is
    explicit and one agent at a time; ``review()``/``observe()`` for any other
    agent is a no-op returning ``[]``.
    """

    def __init__(self, detectors: Optional[Mapping[str, AdvisoryDetector]] = None) -> None:
        self._detectors: Dict[str, AdvisoryDetector] = dict(detectors or {})
        self._lock = threading.Lock()

    def enable(self, agent_id: str, detector: Optional[AdvisoryDetector] = None) -> AdvisoryDetector:
        if not agent_id:
            raise ValueError("agent_id is required to enable the advisory detector")
        with self._lock:
            existing = self._detectors.get(agent_id)
            chosen = detector or existing or AdvisoryDetector()
            self._detectors[agent_id] = chosen
            return chosen

    def enable_for_guard(self, guard: Any, detector: Optional[AdvisoryDetector] = None) -> AdvisoryDetector:
        manifest = getattr(guard, "manifest", None)
        agent_id = getattr(manifest, "agent_id", None)
        if not agent_id:
            raise ValueError("guard has no manifest.agent_id")
        return self.enable(agent_id, detector)

    def disable(self, agent_id: str) -> bool:
        with self._lock:
            return self._detectors.pop(agent_id, None) is not None

    def is_enabled(self, agent_id: str) -> bool:
        return agent_id in self._detectors

    def detector_for(self, agent_id: str) -> Optional[AdvisoryDetector]:
        return self._detectors.get(agent_id)

    def review(self, agent_id: str, spans: Optional[Sequence[Any]] = None) -> List[AdvisoryFinding]:
        detector = self.detector_for(agent_id)
        if detector is None:
            return []
        return detector.review(spans)

    def observe(self, agent_id: str, spans: Optional[Sequence[Any]] = None) -> List[AdvisoryFinding]:
        detector = self.detector_for(agent_id)
        if detector is None:
            return []
        return detector.observe(spans)
