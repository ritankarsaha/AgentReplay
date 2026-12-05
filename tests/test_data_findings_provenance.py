from controlplane.learn.datahygiene import find_data_findings


def _read(span_id, doc_id):
    return {
        "id": span_id, "type": "data_read",
        "output": {"doc_id": doc_id, "doc_updated_at": "t", "source_version": 2, "live_schedule_version": 2},
    }


def _decision(span_id, belief_source=None):
    row = {"flight": "BA123", "believed_depart": "09:00", "listed_depart": "10:00"}
    return {
        "id": span_id, "type": "decision",
        "output": {"considered": [row], "belief_source": belief_source},
    }


def _contradictions(findings):
    return [f for f in findings if f["kind"] == "contradiction"]


def test_contradiction_links_only_its_source_read():
    spans = [_read("r1", "doc-A"), _read("r2", "doc-B"), _decision("d1", "doc-A")]
    (finding,) = _contradictions(find_data_findings(spans))
    assert finding["span_ids"] == ["d1", "r1"]
    assert finding["provenance"] == "known"


def test_unknown_provenance_links_no_reads():
    spans = [_read("r1", "doc-A"), _read("r2", "doc-B"), _decision("d1")]
    (finding,) = _contradictions(find_data_findings(spans))
    assert finding["span_ids"] == ["d1"]
    assert finding["provenance"] == "unknown"