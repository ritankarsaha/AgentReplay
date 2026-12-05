"""Measure advisory-detector precision/recall on a labelled trace corpus.

The repository has no corpus of runs whose *allowed* behaviour is labelled
suspicious, so the default source is deliberately modest: the eight synthetic
failure traces in ``controlplane.learn.benchmark.classifier_cases()``. Every one
of them is an incident, so a default run reports recall honestly but cannot
measure precision (there are no negatives). Point ``--corpus`` at a JSON file to
measure on real data:

    {
      "cases": [
        {"id": "run-1", "incident": true,  "spans": [ ... ingest-shaped spans ... ]},
        {"id": "run-2", "incident": false, "spans": [ ... ]}
      ]
    }

A useful corpus needs both labelled positives (allowed-but-suspicious incidents)
and negatives (clean runs), drawn from the agents the detector would be enabled
for. Run::

    python -m controlplane.scripts.advisory_eval --json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from controlplane.govern.advisory import AdvisoryDetector


def score(flagged: Mapping[str, bool], labels: Mapping[str, bool]) -> Dict[str, Any]:
    """Confusion-matrix scoring; precision/recall are ``None`` when undefined."""
    if set(flagged) != set(labels):
        raise ValueError("every labelled case must have exactly one flag decision")

    true_positive = sum(1 for case, label in labels.items() if label and flagged[case])
    false_positive = sum(1 for case, label in labels.items() if not label and flagged[case])
    false_negative = sum(1 for case, label in labels.items() if label and not flagged[case])
    true_negative = sum(1 for case, label in labels.items() if not label and not flagged[case])

    predicted_positive = true_positive + false_positive
    actual_positive = true_positive + false_negative
    return {
        "cases": len(labels),
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "true_negative": true_negative,
        "precision": (true_positive / predicted_positive) if predicted_positive else None,
        "recall": (true_positive / actual_positive) if actual_positive else None,
    }


def evaluate(
    cases: Sequence[Mapping[str, Any]],
    detector: Optional[AdvisoryDetector] = None,
) -> Dict[str, Any]:
    """Run the detector over each case; a case is flagged when it has a finding."""
    detector = detector or AdvisoryDetector()
    flagged: Dict[str, bool] = {}
    labels: Dict[str, bool] = {}
    findings_by_case: Dict[str, List[str]] = {}
    for case in cases:
        case_id = str(case["id"])
        findings = detector.review(case.get("spans") or [])
        flagged[case_id] = bool(findings)
        labels[case_id] = bool(case.get("incident"))
        findings_by_case[case_id] = [finding.detector for finding in findings]

    result = score(flagged, labels)
    result["flagged_cases"] = sorted(case for case, hit in flagged.items() if hit)
    result["findings"] = {case: detectors for case, detectors in findings_by_case.items() if detectors}
    if not any(not label for label in labels.values()):
        result["caveat"] = (
            "corpus has no negative (clean) cases; precision is vacuous and cannot be "
            "reported as evidence of real-world precision"
        )
    return result


def benchmark_cases() -> List[Dict[str, Any]]:
    """The repo's own labelled traces: all eight are incidents."""
    from controlplane.learn.benchmark import classifier_cases

    return [
        {
            "id": case.id,
            "incident": True,
            "spans": case.spans,
            "source": "controlplane.learn.benchmark.classifier_cases",
        }
        for case in classifier_cases()
    ]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--corpus",
        type=Path,
        help="JSON file with a {'cases': [...]} body; defaults to the synthetic benchmark traces",
    )
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args(argv)

    if args.corpus:
        cases = json.loads(args.corpus.read_text(encoding="utf-8"))["cases"]
    else:
        cases = benchmark_cases()

    result = evaluate(cases)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"cases: {result['cases']}")
        print(f"flagged: {', '.join(result['flagged_cases']) or '(none)'}")
        precision = result["precision"]
        recall = result["recall"]
        print(f"precision: {'n/a' if precision is None else f'{precision:.3f}'}")
        print(f"recall: {'n/a' if recall is None else f'{recall:.3f}'}")
        if "caveat" in result:
            print(f"caveat: {result['caveat']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
