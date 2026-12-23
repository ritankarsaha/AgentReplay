"""Cursor pagination tests for `agentreplay.regression.client.fetch_active_cases`."""

from __future__ import annotations

import httpx

from agentreplay.regression import client as client_module


def _case_payload(case_id: str) -> dict:
    return {
        "id": case_id,
        "title": f"Case {case_id}",
        "entrypoint": "mod:fn",
        "recorded_input": {},
        "tool_spans": [],
        "assertion_spec": None,
        "priority": "P1",
    }


def test_fetch_active_cases_follows_cursor_across_pages(monkeypatch):
    all_cases = [_case_payload(f"case-{i}") for i in range(101)]
    seen_params: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        cursor = request.url.params.get("cursor")
        assert request.url.params.get("envelope") == "true"
        assert request.url.params.get("status") == "active"
        if cursor is None:
            return httpx.Response(
                200,
                json={"items": all_cases[:50], "next_cursor": "c1", "total_count": None},
            )
        if cursor == "c1":
            return httpx.Response(
                200,
                json={"items": all_cases[50:100], "next_cursor": "c2", "total_count": None},
            )
        if cursor == "c2":
            return httpx.Response(
                200,
                json={"items": all_cases[100:], "next_cursor": None, "total_count": None},
            )
        raise AssertionError(f"unexpected cursor {cursor!r}")

    monkeypatch.setattr(
        client_module,
        "_build_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout),
    )

    fetched = client_module.fetch_active_cases(endpoint="http://ingest.test", api_key="k")
    assert [c.case_id for c in fetched] == [f"case-{i}" for i in range(101)]
    assert len(seen_params) == 3


def test_fetch_active_cases_supports_legacy_cases_envelope(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cases": [_case_payload("legacy-1")]})

    monkeypatch.setattr(
        client_module,
        "_build_client",
        lambda timeout: httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout),
    )

    fetched = client_module.fetch_active_cases(endpoint="http://ingest.test", api_key="k")
    assert [c.case_id for c in fetched] == ["legacy-1"]
