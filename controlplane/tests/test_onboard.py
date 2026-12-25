from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import agentreplay
from agentreplay import ScopeViolation
from controlplane.client import ControlPlaneClient
from controlplane.govern import AlertRoute, RetryPolicy, ToolBinding, generate_keypair
from controlplane.onboard import OnboardingError, govern, load_or_create_keypair


class FakeIngest:
    """Just enough of the govern API: idempotent agent registration + monotonic manifests."""

    def __init__(self):
        self.agents, self.manifests, self.calls = {}, {}, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        body = json.loads(request.content) if request.content else {}
        if method == "POST" and path == "/v1/agents":
            from controlplane.govern.identity import agent_id_for

            aid = agent_id_for(body["public_key"])
            self.agents[aid] = body
            return httpx.Response(201, json={"id": aid})
        parts = path.strip("/").split("/")
        if len(parts) >= 4 and parts[1] == "agents":
            aid = parts[2]
            versions = self.manifests.setdefault(aid, [])
            if method == "POST" and parts[3] == "manifests" and len(parts) == 4:
                m = body["manifest"]
                if versions and m["version"] <= max(v["version"] for v in versions):
                    return httpx.Response(409, json={"detail": "version"})
                versions.append(m)
                return httpx.Response(201, json={"manifest": m})
            if method == "GET" and parts[3] == "manifests" and len(parts) == 4:
                return httpx.Response(200, json=[{"version": v["version"]} for v in versions])
            if method == "GET" and parts[3] == "manifest":
                if not versions:
                    return httpx.Response(404, json={})
                return httpx.Response(200, json={"manifest": versions[-1]})
            if method == "GET" and parts[3] == "manifests" and len(parts) == 5:
                return httpx.Response(200, json={"revoked_at": None})
        return httpx.Response(404, json={})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTREPLAY_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AGENTREPLAY_AGENT_PRIVATE_KEY", raising=False)
    fake = FakeIngest()
    http = httpx.Client(base_url="http://ingest.test", transport=httpx.MockTransport(fake.handler))
    client = ControlPlaneClient("ar_key", http=http)
    agentreplay.init(api_key="ar_key", enabled=False)
    yield fake, client
    agentreplay.set_tool_guard(None)


def test_key_is_generated_once_with_private_permissions(env):
    a = load_or_create_keypair("bot")
    b = load_or_create_keypair("bot")
    assert a == b
    from controlplane.onboard import keys_dir

    key_path = keys_dir() / "bot.json"
    assert key_path.is_file()
    if os.name != "nt":
        mode = stat.S_IMODE(os.stat(key_path).st_mode)
        assert mode == 0o600


def test_key_from_env_wins(env, monkeypatch):
    pair = generate_keypair()
    monkeypatch.setenv("AGENTREPLAY_AGENT_PRIVATE_KEY", pair.private_key)
    assert load_or_create_keypair("whatever") == pair


def test_govern_registers_publishes_and_enforces(env):
    fake, client = env
    spent = []

    @agentreplay.tool(name="issue_refund")
    def issue_refund(amount_inr: float) -> str:
        spent.append(amount_inr)
        return "ok"

    @agentreplay.tool(name="delete_account")
    def delete_account(user: str) -> str:
        return "gone"

    g = govern(
        "support-bot",
        allowed_tools=["issue_refund"],
        constraints={"max_spend_inr": 100},
        bindings={"issue_refund": ToolBinding(amount_arg="amount_inr")},
        client=client,
    )
    assert g.published and g.manifest.version == 1 and g.agent_id.startswith("agt_")

    assert issue_refund(amount_inr=60) == "ok"
    with pytest.raises(ScopeViolation) as exc:
        delete_account("u1")  # not in the manifest
    assert exc.value.rule == "tool_not_allowed"
    # that violation halted the run: even an allowed call is now refused
    with pytest.raises(ScopeViolation) as halted:
        issue_refund(amount_inr=1)
    assert halted.value.rule == "run_halted"
    assert spent == [60]


def test_govern_wires_alert_channels_routes_and_retry_policy(env):
    _, client = env

    class RecordingChannel:
        name = "recording"

        def deliver(self, alert):
            return {"ok": True}

    channel = RecordingChannel()
    route = AlertRoute(channels=("recording",), minimum_severity="critical")
    retry_policy = RetryPolicy(attempts=2)

    governed = govern(
        "alerting-bot",
        allowed_tools=["ping"],
        channels=[channel],
        routes=[route],
        retry_policy=retry_policy,
        severity="critical",
        client=client,
    )

    assert governed.monitor.channels["recording"] is channel
    assert governed.monitor.routes == [route]
    assert governed.monitor.retry_policy is retry_policy
    assert governed.monitor.severity == "critical"


def test_spend_cap_denies_the_overspending_call(env):
    _, client = env

    @agentreplay.tool(name="pay")
    def pay(amount_inr: float) -> str:
        return "paid"

    govern("payer", allowed_tools=["pay"], constraints={"max_spend_inr": 100},
           bindings={"pay": ToolBinding(amount_arg="amount_inr")}, client=client)
    assert pay(amount_inr=80) == "paid"
    with pytest.raises(ScopeViolation) as exc:
        pay(amount_inr=30)
    assert exc.value.rule == "spend_cap"


def test_max_tool_calls_per_task(env):
    _, client = env

    @agentreplay.tool(name="ping")
    def ping() -> str:
        return "pong"

    g = govern("pinger", allowed_tools=["ping"], constraints={"max_tool_calls_per_task": 2}, client=client)
    ping(), ping()
    with pytest.raises(ScopeViolation) as exc:
        ping()
    assert exc.value.rule == "max_tool_calls"
    g.guard._halted = False
    g.guard.reset()
    assert ping() == "pong"


def test_second_start_reuses_manifest_and_scope_change_bumps_version(env):
    fake, client = env
    first = govern("bot", allowed_tools=["a"], client=client)
    again = govern("bot", allowed_tools=["a"], client=client)
    assert not again.published and again.manifest.version == first.manifest.version == 1
    widened = govern("bot", allowed_tools=["a", "b"], client=client)
    assert widened.published and widened.manifest.version == 2
    assert len(fake.agents) == 1


def test_expiring_manifest_is_renewed(env):
    _, client = env
    govern("bot", allowed_tools=["a"], ttl=timedelta(hours=1), client=client)
    renewed = govern("bot", allowed_tools=["a"], client=client)  # first one is inside the renew window
    assert renewed.published and renewed.manifest.version == 2


def test_empty_allowlist_and_missing_key_are_rejected(env, monkeypatch):
    _, client = env
    with pytest.raises(OnboardingError):
        govern("bot", allowed_tools=[], client=client)
    monkeypatch.delenv("AGENTREPLAY_API_KEY", raising=False)
    with pytest.raises(OnboardingError):
        govern("bot", allowed_tools=["a"])


def test_close_removes_guard(env):
    _, client = env
    g = govern("bot", allowed_tools=["a"], client=client)
    assert agentreplay.get_tool_guard() is g.guard
    g.close()
    assert agentreplay.get_tool_guard() is None


def test_cli_agent_init_and_list(env, monkeypatch, capsys):
    fake, client = env
    from agentreplay import cli
    import controlplane.client as cpc

    monkeypatch.setenv("AGENTREPLAY_API_KEY", "ar_key")
    monkeypatch.setattr(cpc, "ControlPlaneClient", lambda key, endpoint=None, **kw: client)
    assert cli.main(["agent", "init", "clibot", "--tools", "a,b", "--max-calls", "5"]) == 0
    out = capsys.readouterr().out
    assert "agt_" in out and "v1" in out
    aid = next(iter(fake.agents))
    assert aid in out
    published = fake.manifests[aid][0]
    assert published["constraints"] == {"max_tool_calls_per_task": 5}
    assert published["allowed_tools"] == ["a", "b"]
