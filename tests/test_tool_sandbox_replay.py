from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

import pytest

import agentreplay
from agentreplay import _state, cli
from agentreplay.exceptions import (
    ProductionEndpointError,
    SandboxConfigurationError,
    ScopeViolation,
)
from agentreplay.fingerprint import compute_fingerprint
from agentreplay.guard import GuardDecision
from agentreplay.redaction import REDACTED_VALUE, redact_fields
from agentreplay.replay import (
    RecordedRun,
    mock_tools_mode,
    replay_mode,
    replay_run_from_file,
)
from agentreplay.replay.exceptions import TraceFetchError
from agentreplay.replay.loader import load_run_from_file
from agentreplay.sandbox import (
    SANDBOX_RECORDING_KIND,
    SANDBOX_SPAN_TYPE,
    SandboxConfig,
    SandboxTarget,
    get_sandbox_target,
)
from agentreplay.span import Span
from agentreplay.tool import _build_tool_payload


def _tool_span(name: str, idx: int, args: tuple = (), kwargs: dict | None = None, output=None):
    kw = kwargs or {}
    payload = _build_tool_payload(args, kw)
    fp = compute_fingerprint({"tool": name, "input": payload})
    return Span(
        id=f"tool-span-{name}-{idx}",
        run_id="prod-run-1",
        parent_id=None,
        type="tool",
        name=name,
        input=payload,
        output=output,
        error=None,
        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        duration_ms=1.0,
        fingerprint=fp,
    )


def test_decorator_rejects_non_boolean_sandbox_argument():
    with pytest.raises(TypeError, match="sandbox must be a boolean"):
        @agentreplay.tool(sandbox="true")  # type: ignore[arg-type]
        def bad_str():
            return "nope"

    with pytest.raises(TypeError, match="sandbox must be a boolean"):
        @agentreplay.tool(sandbox=1)  # type: ignore[arg-type]
        def bad_int():
            return "nope"


def test_default_replay_mode_never_runs_even_sandbox_opted_in_tool(monkeypatch):
    calls = []

    @agentreplay.tool(sandbox=True)
    def query_db(q: str) -> str:
        calls.append(q)
        return f"live:{q}"

    # Env vars must NEVER accidentally enable sandbox replay.
    monkeypatch.setenv("AGENTREPLAY_SANDBOX", "1")
    monkeypatch.setenv("AGENTREPLAY_ENVIRONMENT", "sandbox")

    span = _tool_span(query_db.__qualname__, 0, args=("select 1",), output="recorded:select 1")
    with replay_mode([span]) as session:
        assert query_db("select 1") == "recorded:select 1"
        assert calls == []
        assert session.sandbox is None
        assert session.sandbox_spans == []


def test_mock_tools_mode_never_runs_sandbox_opted_in_tool():
    calls = []

    @agentreplay.tool(sandbox=True)
    def query_db(q: str) -> str:
        calls.append(q)
        return "live"

    span = _tool_span(query_db.__qualname__, 0, args=("q",), output="recorded")
    with mock_tools_mode([span]):
        assert query_db("q") == "recorded"
        assert calls == []


def test_sandbox_tools_without_config_refuses():
    with pytest.raises(SandboxConfigurationError, match="without a SandboxConfig"):
        with replay_mode([], sandbox_tools=["query_db"]):
            pass


def test_sandbox_output_without_config_refuses(tmp_path):
    with pytest.raises(SandboxConfigurationError, match="without a SandboxConfig"):
        with replay_mode([], sandbox_output=tmp_path / "sandbox.json"):
            pass


def test_sandbox_opted_in_tool_without_declared_target_refuses():
    calls = []

    @agentreplay.tool(name="db_query", sandbox=True)
    def db_query(sql: str) -> str:
        calls.append(sql)
        return "live"

    cfg = SandboxConfig(environment="sandbox", tools={})
    with replay_mode([], sandbox=cfg):
        with pytest.raises(SandboxConfigurationError, match="has no sandbox target declared"):
            db_query("SELECT 1")
    assert calls == []


def test_non_opted_in_tool_declared_in_sandbox_config_refuses():
    calls = []

    @agentreplay.tool(name="charge_card")
    def charge_card(amount: int) -> str:
        calls.append(amount)
        return "charged"

    cfg = SandboxConfig(
        environment="sandbox",
        tools={"charge_card": SandboxTarget(endpoint="http://localhost:8080/payments")},
    )
    with replay_mode([], sandbox=cfg):
        with pytest.raises(SandboxConfigurationError, match="did not explicitly opt in"):
            charge_card(100)
    assert calls == []


def test_mixed_tools_sandboxed_runs_real_and_non_opted_stays_mocked():
    sandbox_calls = []
    mocked_calls = []

    @agentreplay.tool(name="search_staging", sandbox=True)
    def search_staging(q: str) -> dict:
        target = get_sandbox_target()
        sandbox_calls.append((q, target.endpoint if target else None, os.environ.get("SANDBOX_TOKEN")))
        return {"source": "sandbox", "q": q, "api_key": "secret-sandbox-key"}

    @agentreplay.tool(name="send_email")
    def send_email(to: str) -> str:
        mocked_calls.append(to)
        return "SENT_LIVE_EMAIL"

    email_span = _tool_span("send_email", 0, args=("alice@example.com",), output="MOCKED_EMAIL")
    cfg = SandboxConfig(
        environment="staging",
        tools={
            "search_staging": SandboxTarget(
                endpoint="https://staging-api.example.com/search?api_key=leak",
                environment="staging",
                env={"SANDBOX_TOKEN": "tok-123"},
            )
        },
    )

    with replay_mode([email_span], sandbox=cfg) as session:
        res_search = search_staging("widgets")
        res_email = send_email("alice@example.com")

    assert res_search == {"source": "sandbox", "q": "widgets", "api_key": "secret-sandbox-key"}
    assert res_email == "MOCKED_EMAIL"
    assert mocked_calls == []
    assert sandbox_calls == [("widgets", "https://staging-api.example.com/search?api_key=leak", "tok-123")]
    assert "SANDBOX_TOKEN" not in os.environ
    assert get_sandbox_target() is None

    assert len(session.sandbox_spans) == 1
    sb_span = session.sandbox_spans[0]
    assert sb_span.type == SANDBOX_SPAN_TYPE
    assert sb_span.name == "search_staging"
    assert sb_span.sandbox_endpoint == "https://staging-api.example.com/search"
    assert sb_span.output["api_key"] == REDACTED_VALUE


async def test_async_sandbox_tool_and_error_recording():
    @agentreplay.tool(name="async_db", sandbox=True)
    async def async_db(ok: bool) -> dict:
        if not ok:
            raise ValueError("bad sandbox query")
        return {"ok": True, "target": get_sandbox_target().endpoint}

    cfg = SandboxConfig(
        tools={"async_db": SandboxTarget(endpoint="sqlite:///:memory:")}
    )

    with replay_mode([], sandbox=cfg) as session:
        assert await async_db(True) == {"ok": True, "target": "sqlite:///:memory:"}
        with pytest.raises(ValueError, match="bad sandbox query"):
            await async_db(False)

    assert len(session.sandbox_spans) == 2
    assert session.sandbox_spans[0].error is None
    assert session.sandbox_spans[1].output is None
    assert session.sandbox_spans[1].error == {"type": "ValueError", "message": "bad sandbox query"}


def test_sandbox_tools_subset_keeps_other_opted_in_tool_mocked():
    ran = []

    @agentreplay.tool(name="tool_a", sandbox=True)
    def tool_a() -> str:
        ran.append("a")
        return "sandbox_a"

    @agentreplay.tool(name="tool_b", sandbox=True)
    def tool_b() -> str:
        ran.append("b")
        return "sandbox_b"

    span_b = _tool_span("tool_b", 0, output="mocked_b")
    cfg = SandboxConfig(
        tools={
            "tool_a": "http://localhost:8001",
            "tool_b": "http://localhost:8002",
        }
    )

    with replay_mode([span_b], sandbox=cfg, sandbox_tools=["tool_a"]):
        assert tool_a() == "sandbox_a"
        assert tool_b() == "mocked_b"

    assert ran == ["a"]


@pytest.mark.parametrize(
    "endpoint,allow_external",
    [
        ("http://169.254.169.254/latest/meta-data/", False),
        ("http://[::ffff:169.254.169.254]/latest/meta-data/", False),
        ("http://localhost@prod.example.com/v1", True),
        ("http://metadata.google.internal/computeMetadata/v1/", True),
        ("http://user:pass@localhost:8080", False),
        ("https://agentreplay-ingest.fly.dev", True),
        ("https://api.prod.example.com/v1", False),
        ("https://api.prod.example.com/v1", True),
        ("https://live-payments.example.com", True),
        ("https://production-db.internal:5432/app", True),
        ("https://example.com/prod/v1", True),
        ("http://2852039166/", False),
        ("http://0177.0.0.1/", False),
        ("sqlite:///data/production.db", False),
        ("https://api.stripe.com/v1", False),
    ],
)
def test_guard_rejects_unsafe_endpoints(endpoint, allow_external):
    with pytest.raises(ProductionEndpointError):
        SandboxTarget(endpoint=endpoint, allow_external_hosts=allow_external)


def test_guard_allows_explicit_non_prod_external_staging_when_opted_in():
    target = SandboxTarget(endpoint="https://staging-api.example.com/v1", environment="staging")
    assert target.endpoint == "https://staging-api.example.com/v1"

    explicit = SandboxTarget(
        endpoint="https://custom-target.example.com/v1",
        environment="qa",
        allowed_hosts=("custom-target.example.com",),
    )
    assert explicit.endpoint == "https://custom-target.example.com/v1"


def test_guard_rejects_explicitly_blocked_endpoint():
    with pytest.raises(ProductionEndpointError, match="explicitly blocked"):
        SandboxConfig(
            blocked_hosts=("staging-api.example.com",),
            tools={"t": "https://staging-api.example.com/v1"},
        )


def test_guard_rejects_production_sandbox_config_environment():
    with pytest.raises(ProductionEndpointError, match="production environment"):
        SandboxConfig(environment="production", tools={"t": "http://localhost:8080"})


@pytest.mark.parametrize(
    "var,value",
    [
        ("AGENTREPLAY_ENVIRONMENT", "prod"),
        ("AGENTREPLAY_ENVIRONMENT", "production"),
        ("APP_ENV", "live"),
        ("ENV", "production"),
        ("NODE_ENV", "production"),
    ],
)
def test_guard_rejects_production_process_env(monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    cfg = SandboxConfig(tools={"t": "http://localhost:8080"})
    with pytest.raises(ProductionEndpointError, match=var):
        with replay_mode([], sandbox=cfg):
            pass


def test_guard_rejects_prod_url_hidden_in_target_env():
    with pytest.raises(ProductionEndpointError):
        SandboxTarget(
            endpoint="http://localhost:8080",
            env={"DATABASE_URL": "postgres://prod-db.internal:5432/app"},
        )


def test_guard_rechecks_env_at_call_time(monkeypatch):
    calls = []

    @agentreplay.tool(name="db", sandbox=True)
    def db() -> str:
        calls.append(1)
        return "ok"

    cfg = SandboxConfig(tools={"db": "http://localhost:8080"})
    with replay_mode([], sandbox=cfg):
        monkeypatch.setenv("AGENTREPLAY_ENVIRONMENT", "production")
        with pytest.raises(ProductionEndpointError, match="AGENTREPLAY_ENVIRONMENT"):
            db()
    assert calls == []


def test_sandbox_output_writes_separate_redacted_file_and_never_mixes_with_prod(tmp_path):
    @agentreplay.tool(name="sandbox_tool", sandbox=True)
    def sandbox_tool(email: str) -> dict:
        return {"email": email, "custom_secret": "shh", "status": "ok"}

    # Even if init(enabled=True) was called earlier, sandbox spans must NEVER
    # leak into SpanCollector (the production exporter queue).
    agentreplay.init(api_key="prod-key", project_id="proj")

    out_path = tmp_path / "sandbox_out.json"
    cfg = SandboxConfig(
        environment="sandbox",
        redact=redact_fields(["email", "custom_secret"]),
        tools={"sandbox_tool": "http://localhost:9000"},
    )

    with replay_mode([], sandbox=cfg, sandbox_output=out_path, source_run_id="prod-run-99") as session:
        result = sandbox_tool("alice@example.com")
        assert result["status"] == "ok"

    # Production collector stayed completely empty.
    assert agentreplay.get_recorded_spans() == []
    assert out_path.exists()

    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["kind"] == SANDBOX_RECORDING_KIND
    assert written["source_run_id"] == "prod-run-99"
    assert written["sandbox_run_id"] != "prod-run-99"
    assert len(written["spans"]) == 1
    recorded_span = written["spans"][0]
    assert recorded_span["type"] == SANDBOX_SPAN_TYPE
    assert recorded_span["input"]["args"] == ["alice@example.com"] or isinstance(recorded_span["input"], dict)
    assert recorded_span["output"]["email"] == REDACTED_VALUE
    assert recorded_span["output"]["custom_secret"] == REDACTED_VALUE

    # Sandbox recording cannot be loaded as a production trace or matched as type="tool".
    with pytest.raises(TraceFetchError, match="sandbox recording"):
        load_run_from_file(out_path)
    assert RecordedRun(written["spans"], span_type="tool").remaining_count() == 0
    assert len(session.sandbox_spans) == 1


def test_sandbox_cannot_overwrite_source_trace_file(tmp_path):
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(json.dumps({"id": "r1", "spans": []}))
    cfg = SandboxConfig(tools={"t": "http://localhost:8080"})

    with pytest.raises(SandboxConfigurationError, match="cannot overwrite source trace file"):
        replay_run_from_file(
            str(trace_file),
            "_replay_runner_fixture:boom",
            sandbox=cfg,
            sandbox_output=str(trace_file),
        )


def test_sandbox_respects_installed_tool_guard_without_polluting_prod_collector():
    ran = []

    @agentreplay.tool(name="guarded_tool", sandbox=True)
    def guarded_tool(x: int) -> int:
        ran.append(x)
        return x

    class DenyGuard:
        def check(self, tool_name, args, kwargs):
            return GuardDecision(False, "no_negatives", "negative value denied")

    agentreplay.init(api_key="k", project_id="p")
    agentreplay.set_tool_guard(DenyGuard())
    cfg = SandboxConfig(tools={"guarded_tool": "http://localhost:8080"})

    with replay_mode([], sandbox=cfg):
        with pytest.raises(ScopeViolation, match="no_negatives"):
            guarded_tool(-5)

    assert ran == []
    assert agentreplay.get_recorded_spans() == []


def test_cli_replay_with_sandbox_config_and_output(tmp_path, monkeypatch, capsys):
    mod_name = "_temp_sandbox_cli_agent"
    mod = ModuleType(mod_name)
    ran = []

    @agentreplay.tool(name="ping_sandbox", sandbox=True)
    def ping_sandbox(msg: str) -> dict:
        target = get_sandbox_target()
        ran.append((msg, target.endpoint if target else None))
        return {"pong": msg, "api_key": "sb-secret"}

    def main() -> str:
        agentreplay.init()
        return ping_sandbox("hello")["pong"]

    mod.main = main  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, mod_name, mod)

    trace_file = tmp_path / "trace.json"
    trace_payload = {"id": "prod-run-cli", "spans": [_tool_span("ping_sandbox", 0, args=("hello",), output={"pong": "old"}).to_dict()]}
    trace_file.write_text(json.dumps(trace_payload))

    sandbox_cfg_file = tmp_path / "sandbox.json"
    sandbox_cfg_file.write_text(
        json.dumps(
            {
                "environment": "staging",
                "tools": {"ping_sandbox": {"endpoint": "http://localhost:8123/ping"}},
            }
        )
    )
    sandbox_out_file = tmp_path / "sandbox_recording.json"

    exit_code = cli.main(
        [
            "replay",
            "--file",
            str(trace_file),
            "--entrypoint",
            f"{mod_name}:main",
            "--sandbox-config",
            str(sandbox_cfg_file),
            "--sandbox-output",
            str(sandbox_out_file),
        ]
    )

    assert exit_code == 0
    assert ran == [("hello", "http://localhost:8123/ping")]
    # Original trace file untouched.
    assert json.loads(trace_file.read_text()) == trace_payload
    # Separate sandbox output written and redacted.
    saved = json.loads(sandbox_out_file.read_text())
    assert saved["kind"] == SANDBOX_RECORDING_KIND
    assert saved["spans"][0]["output"]["api_key"] == REDACTED_VALUE
    out = capsys.readouterr().out
    assert "sandbox executed 1 tool call(s)" in out
    assert "wrote separate sandbox recording" in out


def test_cli_sandbox_tool_without_sandbox_config_exits_1(tmp_path, capsys):
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(json.dumps({"spans": []}))

    exit_code = cli.main(
        [
            "replay",
            "--file",
            str(trace_file),
            "--entrypoint",
            "mod:fn",
            "--sandbox-tool",
            "ping_sandbox",
        ]
    )
    assert exit_code == 1
    assert "require --sandbox-config" in capsys.readouterr().err


def test_cli_sandbox_production_config_exits_1(tmp_path, capsys):
    trace_file = tmp_path / "trace.json"
    trace_file.write_text(json.dumps({"spans": []}))
    prod_cfg = tmp_path / "prod_sandbox.json"
    prod_cfg.write_text(
        json.dumps(
            {
                "environment": "sandbox",
                "tools": {"db": "https://api.prod.example.com/v1"},
            }
        )
    )

    exit_code = cli.main(
        [
            "replay",
            "--file",
            str(trace_file),
            "--entrypoint",
            "mod:fn",
            "--sandbox-config",
            str(prod_cfg),
        ]
    )
    assert exit_code == 1
    assert "production endpoint" in capsys.readouterr().err
