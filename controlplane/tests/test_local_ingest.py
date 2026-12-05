from __future__ import annotations

from types import SimpleNamespace

from controlplane.demo import API_KEY, PROJECT_ID, DemoOptions, ingest_env
from controlplane.scripts import _local_ingest
from controlplane.scripts._local_ingest import LocalIngest


def _capture_spawn_env(monkeypatch):
    captured = {}

    class DummyProc:
        def terminate(self):
            captured["terminated"] = True

        def wait(self, timeout=None):
            captured["waited"] = timeout

    def fake_popen(cmd, cwd=None, env=None):
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["env"] = dict(env or {})
        return DummyProc()

    class DummyCon:
        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

        def commit(self):
            captured["committed"] = True

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(_local_ingest.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(_local_ingest.httpx, "get", lambda url, timeout=None: SimpleNamespace(status_code=200))
    monkeypatch.setattr(_local_ingest.sqlite3, "connect", lambda db: DummyCon())
    return captured


def test_local_ingest_defaults_rate_limit_policy_to_fail_open(monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY", "fail_closed")
    captured = _capture_spawn_env(monkeypatch)

    with LocalIngest("ar_phase1_check_key", "proj_phase1") as ingest:
        assert ingest.endpoint.startswith("http://127.0.0.1:")

    assert captured["env"]["AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY"] == "fail_open"
    assert captured["env"]["AGENTREPLAY_INGEST_ENVIRONMENT"] == "development"
    assert captured["env"]["AGENTREPLAY_INGEST_CLASSIFIER_BACKEND"] == "none"
    assert captured["env"]["AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR"] == "1000"
    assert captured["terminated"] is True


def test_local_ingest_preserves_fail_open_with_demo_env_and_allows_override(monkeypatch):
    captured = _capture_spawn_env(monkeypatch)
    options = DemoOptions(mode="replay")

    with LocalIngest(API_KEY, PROJECT_ID, ingest_env(options), owner_email=options.owner):
        pass

    assert captured["env"]["AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY"] == "fail_open"
    assert captured["env"]["AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN"] == options.viewer_token

    captured_override = _capture_spawn_env(monkeypatch)
    with LocalIngest(
        API_KEY,
        PROJECT_ID,
        {"AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY": "fail_closed"},
    ):
        pass

    assert captured_override["env"]["AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY"] == "fail_closed"
