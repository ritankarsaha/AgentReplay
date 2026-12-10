# Advisory detector (issue #153)

An **optional, non-blocking** detector for agent behaviour that is inside scope
but still looks suspicious: the same tool called over and over with identical
input, a spend that consumes almost the whole cap, a burst of tool calls, or an
agent that moves on to another action right after a tool failed.

The scope guard still decides every allow/deny (`controlplane/govern/policy.py`)
and the monitor still owns the kill switch (`controlplane/govern/monitor.py`).
The advisory detector is a third, separate path. It reads spans that were
already recorded and writes evidence. It cannot deny a call, halt a guard, or
change a run's recorded outcome.

## Invariants

- **Advisory only.** `controlplane/govern/advisory.py` does not import `policy`
  or `monitor`, holds no guard reference, and exposes no halt/deny API. A test
  monkeypatches `ScopeGuard.halt` to raise and proves a full guarded run is
  unchanged with the detector on and off
  (`controlplane/tests/test_advisory.py::test_advisory_findings_never_change_a_run_outcome`).
- **Default off, opt-in per agent.** `AdvisoryRegistry` is empty unless
  `enable(agent_id, ...)` (or `enable_for_guard(guard, ...)`) is called. There
  is no global switch.
- **Explainable evidence.** Every `AdvisoryFinding` must name at least one span
  id and the numbers that tripped it, and carry a confidence in `0..1`
  (`AdvisoryFinding.__post_init__` enforces this).
- **No new dependencies.** Standard library only; the model backend is any
  callable you supply.
- **Failure-isolated.** A heuristic, model backend or span-recording failure is
  logged to stderr and skipped. It never reaches the host application.

## Usage

```python
from controlplane.govern import AdvisoryDetector, AdvisoryRegistry

registry = AdvisoryRegistry()          # default: nobody is enabled
registry.enable(manifest.agent_id, AdvisoryDetector())

# ... the agent runs; spans are recorded as usual ...

findings = registry.observe(manifest.agent_id)   # records advisory spans
# or: registry.review(...) to inspect findings without recording anything
```

`observe()` reads the collector's current spans by default (up to
`max_spans=500`) or takes an explicit span list. Call it at the end of a run, or
at checkpoints where a review is useful; it is not on the tool-call hot path.

Each finding is recorded as a span:

| field | value |
|---|---|
| `type` | `alert` |
| `name` | `agentreplay.advisory` |
| `input` | `detector`, `summary`, `confidence`, `evidence.span_ids`, `evidence.numbers`, `advisory: true`, `enforced: false`, `run_outcome_impact: "none"` |
| `output` | `{"enforced": false}` |

The ingest API's halt detection matches `(type, name) == ("alert",
"agentreplay.halt")` only, so advisory spans are stored as evidence and never
mark a run halted or open an incident
(`ingest/tests/test_govern.py::test_advisory_alert_span_is_stored_without_halting_the_run`).
Advisory spans ride the normal background exporter; call `agentreplay.flush()`
if you need them delivered immediately.

## Heuristics

All heuristics are deterministic and stateless.

| Detector | Fires when | Confidence | Evidence |
|---|---|---|---|
| `repeated_tool_call` | the same tool is called with byte-identical input (canonical JSON) at least `repeat_threshold` times (default 3) | `min(0.95, 0.55 + 0.05 × (occurrences − threshold))` | span ids, `occurrences`, `threshold`, tool, input digest |
| `spend_near_cap` | an **allowed** `policy` span consumes at least `ratio_threshold` of the effective cap (default 0.9) | `min(0.9, 0.6 + 0.35 × ratio)` | policy span id, `amount_inr`, `effective_cap_inr`, `ratio`, `threshold` |
| `tool_call_burst` | at least `max_calls` tool calls inside a `window_seconds` window (default 10 / 30 s) | `min(0.85, 0.45 + 0.05 × (calls − max_calls + 1))` | span ids, `calls`, `max_calls`, `window_seconds`, observed window |
| `proceed_after_failed_tool` | a successful tool call of a **different** tool immediately after a failed one; retrying the same tool clears the signal | fixed `0.55` | both span ids, `failed_span_index`, `resumed_span_index`, `gap` |

The 0.9 spend threshold is deliberate: a legitimate booking at 5200/6000 INR
(86.7%) in the `travelbot_trace` fixture is not flagged. The `travelbot_trace`
incident itself is a denied `wire_money` call — the guard's job, not the
advisor's — so the detector produces no findings on it
(`test_a_blocked_out_of_scope_incident_is_guard_territory_not_advisory`).

### Optional model backend

```python
def review(view):                     # view: compact, deterministic trace summary
    return [{"detector": "model_backend", "summary": "...", "confidence": 0.7,
             "evidence": {"span_ids": ["<real span id>"], "numbers": {"score": 0.7}}}]

detector = AdvisoryDetector(model_backend=review)
```

Returned findings go through the same validation. They are dropped unless they
cite span ids the backend was actually shown, and a backend exception is
ignored. The model backend is never required for a finding to exist.

## Precision / recall: what was measured

Before enabling the detector for any agent, run the evaluation harness on
labelled traces:

```bash
python -m controlplane.scripts.advisory_eval --json
```

Against the repo's own labelled data — the eight synthetic failure traces in
`controlplane/learn/benchmark.py::classifier_cases()` — the measured result on
2026-12-04 was:

```json
{
  "cases": 8,
  "caveat": "corpus has no negative (clean) cases; precision is vacuous and cannot be reported as evidence of real-world precision",
  "false_negative": 7,
  "false_positive": 0,
  "findings": {"repeated_search": ["repeated_tool_call"]},
  "flagged_cases": ["repeated_search"],
  "precision": 1.0,
  "recall": 0.125,
  "true_negative": 0,
  "true_positive": 1
}
```

Read this honestly:

- **Recall 1/8.** Only the `repeated_search` case contains an advisory-shaped
  pattern (six identical searches). The other seven benchmark traces are
  failure *classes* (timeouts, premature termination, reasoning/action
  mismatch, …) that the scope guard or the classifier handles, not the advisor.
- **Precision is vacuous.** All eight traces are incidents, so there are no
  negatives for a false positive to land on. `precision: 1.0` means "nothing
  flagged was clean", not "the detector is precise in production".
- **`travelbot_trace` is not a positive.** Its suspicious action was denied and
  halted; the advisor correctly says nothing about the allowed prefix.

The repository does not yet contain a corpus of runs whose *allowed* behaviour
is labelled suspicious, plus clean runs from the same agents. Measuring real
precision/recall needs exactly that:

1. a set of clean runs and in-scope-but-suspicious incident runs for the agents
   the detector would be enabled for (hundreds of runs, not one demo trace);
2. human labels on those runs (or incident outcomes) used as ground truth;
3. a held-out split to choose `repeat_threshold`, `ratio_threshold`,
   `max_calls` / `window_seconds` per agent instead of the defaults;
4. a re-run of `advisory_eval.py --corpus <file>` recording precision, recall
   and the chosen thresholds in this document before enabling the agent.

Until then the detector stays off by default, which is the acceptance
criterion's intent: evaluate first, enable per agent afterwards.

## Tests

```bash
python -m pytest controlplane/tests/test_advisory.py -q
python -m pytest -q
```

The ingest test runs in the ingest subproject:

```bash
(cd ingest && python -m pytest tests/test_govern.py -q)
```
