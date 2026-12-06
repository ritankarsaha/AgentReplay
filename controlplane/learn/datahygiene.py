"""Data-hygiene findings from `data_read` and `decision` spans: stale documents and facts that
contradict live data. Pure comparison of recorded values; no model involved."""

from __future__ import annotations

from typing import Any, Dict, List

from controlplane.learn.causation import ordered


def find_data_findings(spans: List[dict]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    reads = [s for s in ordered(spans) if s["type"] == "data_read"]
    for span in reads:
        out = span.get("output") or {}
        if out.get("source_version", 0) < out.get("live_schedule_version", 0):
            findings.append(
                {
                    "kind": "stale_doc",
                    "doc_id": out["doc_id"],
                    "doc_updated_at": out["doc_updated_at"],
                    "source_version": out["source_version"],
                    "live_schedule_version": out["live_schedule_version"],
                    "span_ids": [span["id"]],
                    "action": f"Refresh {out['doc_id']} to schedule v{out['live_schedule_version']} before the agent reads it.",
                }
            )

    for span in ordered(spans):
        if span["type"] != "decision":
            continue
        out = span.get("output") or {}
        source_doc = out.get("belief_source")  # doc id the decision relied on
        for row in out.get("considered", []):
            if row.get("believed_depart") != row.get("listed_depart"):
                if source_doc is None:
                    linked_reads = []
                    provenance = "unknown"
                else:
                    linked_reads = [
                        r["id"]
                        for r in reads
                        if (r.get("output") or {}).get("doc_id") == source_doc
                    ]
                    provenance = "known"

                findings.append(
                    {
                        "kind": "contradiction",
                        "fact": f"departure time of {row['flight']}",
                        "document_value": row["believed_depart"],
                        "live_value": row["listed_depart"],
                        "source_doc_id": source_doc,
                        "provenance": provenance,
                        "span_ids": [span["id"]] + linked_reads,
                        "action": f"Reconcile the document with the live schedule for {row['flight']}.",
                    }
                )
    return findings