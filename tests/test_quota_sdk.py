from __future__ import annotations

import uuid
import warnings
from datetime import datetime, timezone

import httpx
import pytest

from agentreplay.cli import main
from agentreplay.collector import SpanCollector
from agentreplay.config import Config
from agentreplay.doctor import run_doctor
from agentreplay.exceptions import QuotaExceededError, QuotaWarning
from agentreplay.exporter import BackgroundExporter
from agentreplay.regression.client import fetch_active_cases
from agentreplay.replay.exceptions import TraceFetchError
from agentreplay.replay.loader import fetch_run
from agentreplay.span import Span


def _span() -> Span:
    return Span(
        id=str(uuid.uuid4()),
        run_id="run-q",
        parent_id=None,
        type="llm",
        name="chat",
        input={"model": "m"},
        output={"ok": True},
        error=None,
        started_at=datetime.now(timezone.utc),
        duration_ms=1.0,
        fingerprint="fp",
    )


def test_exporter_surfaces_soft_quota_warning_once(capsys):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202,
            json={"accepted": 1},
            headers={
                "X-AgentReplay-Quota-Warning": "Approaching monthly spans limit (4,500 / 5,000)"
            },
        )

    collector = SpanCollector()
    collector.add(_span())
    collector.add(_span())
    exp = BackgroundExporter(
        Config(api_key="ar_test", enabled=True),
        collector=collector,
        max_batch_size=1,
        client=httpx.Client(base_url="http://t", transport=httpx.MockTransport(handler)),
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        exp.flush()

    assert exp.last_quota_warning == "Approaching monthly spans limit (4,500 / 5,000)"
    assert len([w for w in caught if issubclass(w.category, QuotaWarning)]) == 1
    assert capsys.readouterr().err.count("Approaching monthly spans limit") == 1


def test_exporter_handles_402_quota_exceeded_and_optionally_raises(capsys):
    payload = {
        "detail": "Monthly span limit exceeded (5,000 / 5,000).",
        "code": "quota_exceeded",
        "metric": "spans",
        "plan": "free",
        "used": 5000,
        "limit": 5000,
        "period": "2026-12",
        "upgrade_url": "https://app.agentreplay.dev/billing",
    }

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json=payload)

    collector = SpanCollector()
    collector.add(_span())
    exp = BackgroundExporter(
        Config(api_key="ar_test", enabled=True),
        collector=collector,
        client=httpx.Client(base_url="http://t", transport=httpx.MockTransport(handler)),
    )
    exp.flush()
    assert isinstance(exp.last_quota_error, QuotaExceededError)
    assert exp.last_quota_error.metric == "spans"
    assert exp.last_quota_error.limit == 5000
    assert "plan quota exceeded (402)" in capsys.readouterr().err

    strict_collector = SpanCollector()
    strict_collector.add(_span())
    strict_exp = BackgroundExporter(
        Config(api_key="ar_test", enabled=True),
        collector=strict_collector,
        raise_on_quota_exceeded=True,
        client=httpx.Client(base_url="http://t", transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(QuotaExceededError, match="Monthly span limit exceeded"):
        strict_exp.flush()


def test_doctor_surfaces_402_and_soft_warning():
    def handler_402(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200)
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"runs": []})
        return httpx.Response(402, json={"detail": "Monthly span limit exceeded"})

    checks = run_doctor(
        endpoint="http://x",
        api_key="ar_testkey_12345",
        client=httpx.Client(transport=httpx.MockTransport(handler_402)),
    )
    assert not checks[-1].ok
    assert "Quota exceeded (402)" in checks[-1].detail

    def handler_warn(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200)
        if request.url.path == "/v1/runs":
            return httpx.Response(200, json={"runs": []})
        return httpx.Response(
            202,
            json={"accepted": 1},
            headers={"X-AgentReplay-Quota-Warning": "85% used"},
        )

    warn_checks = run_doctor(
        endpoint="http://x",
        api_key="ar_testkey_12345",
        client=httpx.Client(transport=httpx.MockTransport(handler_warn)),
    )
    assert warn_checks[-1].ok
    assert "85% used" in warn_checks[-1].detail


def test_loader_and_regression_client_surface_402(monkeypatch):
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(402, json={"detail": "Plan limit hit"})
    )
    monkeypatch.setattr(
        "agentreplay.replay.loader._build_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )
    monkeypatch.setattr(
        "agentreplay.regression.client._build_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )

    with pytest.raises(TraceFetchError, match="402 Plan quota exceeded"):
        fetch_run("run-1", endpoint="http://x", api_key="k")

    with pytest.raises(TraceFetchError, match="402 Plan quota exceeded"):
        fetch_active_cases(endpoint="http://x", api_key="k")


def test_cli_usage_command(monkeypatch, capsys):
    def fake_get(url, params=None, headers=None, timeout=None):
        assert url == "http://x/v1/usage/summary"
        return httpx.Response(
            200,
            json={
                "project_id": "proj_1",
                "period_month": "2026-12",
                "deployment_mode": "hosted",
                "metered": True,
                "plan": "free",
                "plan_name": "Free",
                "billing_status": "active",
                "spans": {"used": 4200, "limit": 5000, "warning": "84% used"},
                "llm_calls": {"used": 10, "limit": 50},
                "projects": {"used": 1, "limit": 1},
                "seats": {"used": 1, "limit": 1},
                "soft_warning": "Approaching monthly spans limit",
            },
        )

    monkeypatch.setattr("httpx.get", fake_get)
    rc = main(["usage", "--endpoint", "http://x", "--api-key", "ar_123"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "4,200 / 5,000" in captured.out
    assert "Approaching monthly spans limit" in captured.err
