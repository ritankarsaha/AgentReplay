"""Phase 0 of ingest observability: the new settings and their invariants.

Contract lives in docs/observability.md. `conftest.py` already points
`Settings` away from the real `ingest/.env`, so these see only the env vars
each test sets.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import DEFAULT_QUEUE_NAME, Settings


def test_defaults_are_safe():
    s = Settings()
    assert s.metrics_token is None
    assert s.metrics_enabled is False  # /metrics must be opt-in
    assert s.log_format == "json"
    assert s.log_level == "INFO"
    assert s.queue_name == DEFAULT_QUEUE_NAME == "celery"
    assert 0 < s.readiness_timeout_s <= 4.0
    assert s.queue_depth_cache_s >= 0


@pytest.mark.parametrize("raw", ["", "   ", "\t"])
def test_blank_metrics_token_means_disabled(monkeypatch, raw):
    # `.env.example` ships `METRICS_TOKEN=`; that must not become an empty secret.
    monkeypatch.setenv("AGENTREPLAY_INGEST_METRICS_TOKEN", raw)
    s = Settings()
    assert s.metrics_token is None
    assert s.metrics_enabled is False


def test_metrics_token_enables_endpoint(monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_METRICS_TOKEN", "s3cret")
    s = Settings()
    assert s.metrics_token == "s3cret"
    assert s.metrics_enabled is True


def test_log_level_is_normalised(monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_LOG_LEVEL", " debug ")
    assert Settings().log_level == "DEBUG"


@pytest.mark.parametrize("name,value", [
    ("LOG_LEVEL", "loud"),
    ("LOG_FORMAT", "xml"),
    ("READINESS_TIMEOUT_S", "0"),
    ("READINESS_TIMEOUT_S", "-1"),
    ("READINESS_TIMEOUT_S", "4.5"),  # would blow Fly's 5s check budget
    ("QUEUE_DEPTH_CACHE_S", "-1"),
    ("QUEUE_DEPTH_CACHE_S", "120"),
])
def test_invalid_values_fail_fast(monkeypatch, name, value):
    monkeypatch.setenv(f"AGENTREPLAY_INGEST_{name}", value)
    with pytest.raises((ValidationError, ValueError)):
        Settings()


def test_celery_default_queue_follows_settings():
    # The queue-depth gauge reads Settings.queue_name; Celery must route to the
    # same list or the metric would silently measure the wrong queue.
    from app.celery_app import celery_app

    assert celery_app.conf.task_default_queue == Settings().queue_name
