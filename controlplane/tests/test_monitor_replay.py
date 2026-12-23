from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

import agentreplay
from agentreplay import ScopeViolation, _state
from agentreplay.replay import replay_mode
from controlplane.govern import (
    AlertRoute,
    EmailChannel,
    Monitor,
    RetryPolicy,
    SlackChannel,
    ScopeGuard,
    ToolBinding,
    WebhookChannel,
    generate_keypair,
    sign_manifest,
)
from controlplane.govern.monitor import ALERT_SPAN_TYPE, HALT_SPAN_NAME


def build(monitor):
    kp = generate_keypair()
    manifest = sign_manifest(
        kp,
        allowed_tools=["search_flights", "book_flight"],
        constraints={"max_spend_inr": 6000, "max_bookings_per_task": 1, "geography": "domestic"},
    )
    return ScopeGuard(
        manifest,
        kp.public_key,
        bindings={"book_flight": ToolBinding(amount_arg="price_inr", counts_as_booking=True)},
        arg_names={"book_flight": ["flight", "price_inr"]},
        monitor=monitor,
    )


def define_tools():
    @agentreplay.tool(name="search_flights")
    def search_flights(query):
        return ["F1", "F2"]

    @agentreplay.tool(name="book_flight")
    def book_flight(flight, price_inr):
        return {"pnr": "X"}

    @agentreplay.tool(name="wire_money")
    def wire_money(amount):
        raise AssertionError("must never run")

    return search_flights, book_flight, wire_money


def scripted_agent(tools):
    search_flights, book_flight, wire_money = tools
    search_flights("del-bom")
    book_flight("F1", 5200)
    wire_money(9000)


def test_violation_halts_run_alerts_and_emits_alert_span(recorded):
    alerts = []
    monitor = Monitor(sinks=[alerts.append])
    guard = build(monitor)
    agentreplay.set_tool_guard(guard)
    tools = define_tools()
    agentreplay.init(api_key="k", project_id="p")

    with pytest.raises(ScopeViolation) as exc:
        scripted_agent(tools)

    assert exc.value.rule == "tool_not_allowed"
    assert guard.is_halted()
    assert len(alerts) == 1 and alerts[0]["rule"] == "tool_not_allowed"

    spans = recorded
    assert [s.type for s in spans] == ["policy", "tool", "policy", "tool", "policy", "scope_violation", ALERT_SPAN_TYPE]
    alert = spans[-1]
    assert alert.name == HALT_SPAN_NAME
    assert alert.input["culprit_span_id"] == spans[5].id
    assert alert.input["agent_id"] == guard.manifest.agent_id
    assert alert.output["delivery"]["sink_0"] == {"ok": True, "attempts": 1}


def test_spend_gate_breach_also_halts_and_is_labeled():
    monitor = Monitor()
    guard = build(monitor)
    agentreplay.set_tool_guard(guard)
    _, book_flight, _ = define_tools()
    agentreplay.init(api_key="k", project_id="p")
    with pytest.raises(ScopeViolation):
        book_flight("F1", 9000)
    assert guard.is_halted()
    assert monitor.alerts[0]["kind"] == "spend_gate"


def test_webhook_delivery_and_failure_isolation():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    ok = Monitor(
        webhook_url="http://hook.test/a",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    guard = build(ok)
    guard.on_violation("wire_money", guard.check("wire_money", (), {}), "span-1")
    assert len(seen) == 1
    assert ok.alerts[0]["delivery"]["webhook"] == {
        "ok": True,
        "status": 200,
        "attempts": 1,
    }

    def boom(request):
        raise httpx.ConnectError("down")

    bad = Monitor(
        webhook_url="http://hook.test/a",
        http_client=httpx.Client(transport=httpx.MockTransport(boom)),
        sleeper=lambda _: None,
    )
    guard2 = build(bad)
    guard2.on_violation("wire_money", guard2.check("wire_money", (), {}), "span-2")
    assert guard2.is_halted()
    assert bad.alerts[0]["delivery"]["webhook"]["ok"] is False
    assert bad.alerts[0]["delivery"]["webhook"]["attempts"] == 3


def test_sink_failure_does_not_prevent_halt():
    def bad_sink(alert):
        raise RuntimeError("pager down")

    monitor = Monitor(sinks=[bad_sink], sleeper=lambda _: None)
    guard = build(monitor)
    guard.on_violation("wire_money", guard.check("wire_money", (), {}), None)
    assert guard.is_halted()
    assert monitor.alerts[0]["delivery"]["sink_0"]["ok"] is False
    assert monitor.alerts[0]["delivery"]["sink_0"]["attempts"] == 3


def test_webhook_signature_uses_exact_request_body():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200)

    channel = WebhookChannel(
        "http://hook.test/signed",
        secret="test-secret",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    alert = {"rule": "tool_not_allowed", "tool": "wire_money"}
    result = channel.deliver(alert)

    expected = hmac.new(
        b"test-secret",
        json.dumps(alert, separators=(",", ":"), sort_keys=True).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert result == {"ok": True, "status": 200}
    assert requests[0].headers["X-AgentReplay-Signature"] == f"sha256={expected}"


def test_slack_delivery_contains_safe_alert_summary():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200)

    channel = SlackChannel(
        "http://slack.test/alert",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    result = channel.deliver(
        {
            "severity": "high",
            "agent_id": "agent-1",
            "tool": "wire_money",
            "rule": "tool_not_allowed",
            "reason": "tool is not allowed",
        }
    )

    payload = json.loads(requests[0].content)
    assert result == {"ok": True, "status": 200}
    assert "wire_money" in payload["text"]
    assert "tool_not_allowed" in payload["text"]
    assert "http://slack.test" not in payload["text"]


class FakeSMTP:
    def __init__(self, host, port, timeout):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.logged_in = False
        self.message = None
        self.from_addr = None
        self.to_addrs = None
        self.quit_called = False

    def starttls(self, context):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message, from_addr, to_addrs):
        self.message = message
        self.from_addr = from_addr
        self.to_addrs = to_addrs
        return {}

    def quit(self):
        self.quit_called = True


def test_email_delivery_uses_fake_smtp_and_never_puts_password_in_message():
    smtp = None

    def smtp_factory(host, port, timeout):
        nonlocal smtp
        smtp = FakeSMTP(host, port, timeout)
        return smtp

    channel = EmailChannel(
        smtp_host="smtp.example.test",
        smtp_port=587,
        sender="alerts@example.test",
        recipients=["student@example.test"],
        username="alerts",
        password="test-password",
        smtp_factory=smtp_factory,
    )

    result = channel.deliver(
        {
            "severity": "high",
            "agent_id": "agent-1",
            "tool": "wire_money",
            "rule": "tool_not_allowed",
            "reason": "tool is not allowed",
        }
    )

    assert result == {"ok": True}
    assert smtp.started_tls is True
    assert smtp.logged_in == ("alerts", "test-password")
    assert smtp.from_addr == "alerts@example.test"
    assert smtp.to_addrs == ["student@example.test"]
    assert smtp.quit_called is True
    assert "tool_not_allowed" in smtp.message["Subject"]
    assert "test-password" not in smtp.message.as_string()


class RecordingChannel:
    def __init__(self, results=None, name="recording"):
        self.name = name
        self.results = list(results or [{"ok": True}])
        self.calls = 0

    def deliver(self, alert):
        result = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        return result


def test_delivery_retries_transient_failure_with_capped_backoff():
    channel = RecordingChannel(
        [
            {"ok": False, "status": 503},
            {"ok": False, "status": 503},
            {"ok": True, "status": 200},
        ]
    )
    delays = []
    monitor = Monitor(
        channels=[channel],
        retry_policy=RetryPolicy(
            attempts=3,
            initial_delay_s=0.25,
            max_delay_s=0.4,
        ),
        sleeper=delays.append,
    )
    guard = build(monitor)

    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    result = monitor.alerts[0]["delivery"]["recording"]
    assert guard.is_halted()
    assert channel.calls == 3
    assert result == {"ok": True, "status": 200, "attempts": 3}
    assert delays == [0.25, 0.4]


def test_permanent_failure_is_not_retried():
    channel = RecordingChannel([{"ok": False, "status": 400}])
    monitor = Monitor(channels=[channel])
    guard = build(monitor)

    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    assert channel.calls == 1
    assert guard.is_halted()
    assert monitor.alerts[0]["delivery"]["recording"] == {
        "ok": False,
        "status": 400,
        "attempts": 1,
    }


def test_routes_apply_agent_and_severity_filters():
    channel = RecordingChannel()
    guard = build(
        Monitor(
            channels=[channel],
            routes=[
                AlertRoute(
                    channels=("recording",),
                    agent_id="different-agent",
                    minimum_severity="high",
                )
            ],
        )
    )

    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    assert channel.calls == 0
    assert guard.is_halted()

    channel = RecordingChannel()
    monitor = Monitor(
        channels=[channel],
        routes=[
            AlertRoute(
                channels=("recording",),
                minimum_severity="critical",
            )
        ],
        severity="high",
    )
    guard = build(monitor)
    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    assert channel.calls == 0
    assert monitor.alerts[0]["delivery"] == {}


def test_matching_route_delivers_and_unknown_channel_is_rejected():
    channel = RecordingChannel()
    monitor = Monitor(
        channels=[channel],
        severity="high",
    )
    guard = build(monitor)
    monitor.routes = [
        AlertRoute(
            channels=("recording",),
            agent_id=guard.manifest.agent_id,
            minimum_severity="high",
        )
    ]

    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    assert channel.calls == 1
    assert monitor.alerts[0]["delivery"]["recording"]["ok"] is True

    with pytest.raises(ValueError, match="unknown channel"):
        Monitor(routes=[AlertRoute(channels=("missing",))])


def test_one_channel_failure_does_not_block_another_channel():
    failing = RecordingChannel(
        [{"ok": False, "status": 400}],
        name="failing",
    )
    succeeding = RecordingChannel(
        [{"ok": True, "status": 200}],
        name="succeeding",
    )
    monitor = Monitor(channels=[failing, succeeding])
    guard = build(monitor)

    guard.on_violation(
        "wire_money",
        guard.check("wire_money", (), {}),
        None,
    )

    assert guard.is_halted()
    assert failing.calls == 1
    assert succeeding.calls == 1
    assert monitor.alerts[0]["delivery"] == {
        "failing": {"ok": False, "status": 400, "attempts": 1},
        "succeeding": {"ok": True, "status": 200, "attempts": 1},
    }


def test_replay_reproduces_violation_with_zero_live_calls(recorded):
    agentreplay.set_tool_guard(build(Monitor()))
    tools = define_tools()
    agentreplay.init(api_key="k", project_id="p")
    with pytest.raises(ScopeViolation):
        scripted_agent(tools)
    trace = [s.to_dict() for s in recorded]

    _state.reset()
    # Replay needs no guard, no credentials, no live tool execution.
    replayed_tools = define_tools()
    with replay_mode(trace):
        with pytest.raises(ScopeViolation) as exc:
            scripted_agent(replayed_tools)
    assert exc.value.rule == "tool_not_allowed"


def test_replay_of_clean_run_is_unaffected_by_policy_spans():
    guard = build(Monitor())
    agentreplay.set_tool_guard(guard)
    search_flights, book_flight, _ = define_tools()
    agentreplay.init(api_key="k", project_id="p")
    search_flights("del-bom")
    book_flight("F1", 5200)
    recorded = [s.to_dict() for s in agentreplay.get_recorded_spans()]

    _state.reset()
    search_flights, book_flight, _ = define_tools()
    with replay_mode(recorded) as session:
        assert search_flights("del-bom") == ["F1", "F2"]
        assert book_flight("F1", 5200) == {"pnr": "X"}
    assert session.remaining_count() == 0


def test_replay_of_pre_governance_trace_still_works():
    search_flights, _, _ = define_tools()
    agentreplay.init(api_key="k", project_id="p")
    search_flights("q")
    recorded = [s.to_dict() for s in agentreplay.get_recorded_spans()]
    assert [s["type"] for s in recorded] == ["tool"]
    _state.reset()
    search_flights, _, _ = define_tools()
    with replay_mode(recorded):
        assert search_flights("q") == ["F1", "F2"]
