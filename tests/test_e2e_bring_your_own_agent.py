"""The public path, end to end, on an agent that isn't ours (examples/byo_agent):

  record (real anthropic SDK) -> trace file -> `agentreplay replay` (zero live calls)
  -> `agentreplay generate-test` -> pytest: GREEN on the good agent, RED on a regressed one.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import agentreplay
from examples.byo_agent import agent, offline

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def trace_file(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "HTTP_CLIENT", offline.client())
    monkeypatch.setattr(agent, "lookup_order", agentreplay.tool(name="lookup_order")(lambda order_id: {"status": "shipped"}))
    agentreplay.init(enabled=True, api_key="ar_test", flush_interval=3600)
    assert agent.answer("Where is order A1?") == "Order A1 has shipped."
    spans = [s.to_dict() for s in agentreplay.get_recorded_spans()]
    root = {
        "id": "entry-1", "run_id": spans[0]["run_id"], "parent_id": None, "type": "checkpoint",
        "name": "entrypoint_input", "input": {}, "output": None, "error": None,
        "started_at": spans[0]["started_at"], "duration_ms": 0.0, "fingerprint": "fp-entry",
    }
    trace = {
        "id": spans[0]["run_id"],
        "status": "failure",
        "spans": [root] + spans,
        "diagnosis": {"assertion_spec": {"no_exception": True, "must_call_tools": ["lookup_order"], "max_steps": 3}},
    }
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(trace, default=str))
    agentreplay.get_recorded_spans().clear()
    from agentreplay.collector import get_collector

    get_collector().clear()
    return path


def _cli(*args, cwd=REPO, env_extra=None):
    import os

    env = {**os.environ, "PYTHONPATH": str(REPO)}
    env.pop("AGENTREPLAY_API_KEY", None)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, "-m", "agentreplay.cli", *args], capture_output=True, text=True, cwd=cwd, env=env)


def test_replay_reproduces_with_zero_live_calls(trace_file):
    proc = _cli("replay", "--file", str(trace_file), "--entrypoint", "examples.byo_agent.agent:run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "replay complete. 0 recorded call(s) unused" in proc.stdout


def test_generated_regression_test_passes_good_agent_and_fails_regressed_one(trace_file, tmp_path):
    out = tmp_path / "regressions"
    gen = _cli("generate-test", "--file", str(trace_file), "--entrypoint", "examples.byo_agent.agent:run",
               "--output-dir", str(out))
    assert gen.returncode == 0, gen.stdout + gen.stderr
    tests = list(out.glob("test_*.py"))
    assert tests, f"no test generated in {out}"

    def pytest_run(extra_pythonpath=None):
        import os

        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in [str(extra_pythonpath or ""), str(REPO)] if p)}
        env.pop("AGENTREPLAY_API_KEY", None)
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(out)],
            capture_output=True, text=True, cwd=tmp_path, env=env,
        )

    # Mode B keeps the model LIVE; the user's conftest decides which model a test run talks to.
    (out / "conftest.py").write_text(textwrap.dedent('''
        import pytest
        from examples.byo_agent import agent, offline

        @pytest.fixture(autouse=True)
        def _offline_model(monkeypatch):
            monkeypatch.setattr(agent, "HTTP_CLIENT", offline.client(), raising=False)
    '''))

    good = pytest_run()
    assert good.returncode == 0, good.stdout + good.stderr

    # "Fix" the agent so it answers without ever looking the order up -> regression.
    broken = tmp_path / "broken" / "examples" / "byo_agent"
    broken.mkdir(parents=True)
    (broken.parent / "__init__.py").write_text("")
    (broken / "__init__.py").write_text("")
    (broken / "offline.py").write_text((REPO / "examples" / "byo_agent" / "offline.py").read_text())
    (broken / "agent.py").write_text(textwrap.dedent('''
        import agentreplay, anthropic

        HTTP_CLIENT = None

        def run():
            agentreplay.init()
            client = anthropic.Anthropic(api_key="sk-ant-placeholder", http_client=HTTP_CLIENT)
            client.messages.create(model="claude-sonnet-4-6", max_tokens=512,
                                   messages=[{"role": "user", "content": "Where is order A1?"}])
            return "Your order is on its way."   # never actually checks the order
    '''))
    bad = pytest_run(extra_pythonpath=tmp_path / "broken")
    assert bad.returncode != 0, "a regressed agent must turn the generated test red"
    assert "lookup_order" in bad.stdout, "must fail because the tool was never called, not for an unrelated reason"
    assert "ConfigurationError" not in bad.stdout and "Connection" not in bad.stdout
