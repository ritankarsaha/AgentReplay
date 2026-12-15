from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

import agentreplay
from controlplane.govern.broker import (
    AccessDenied,
    AirlineConnector,
    BaseConnector,
    Broker,
    CardConnector,
    Connector,
    ConnectorAuditEvent,
    HttpCredentialBackend,
    InMemoryCredentialBackend,
    InMemoryTokenStore,
    ReferenceConnector,
    TokenRecord,
    token_id_for,
)
from controlplane.govern.conformance import assert_connector_conforms


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def test_issue_stores_only_the_hash_and_authorizes():
    store = InMemoryTokenStore()
    broker = Broker(store)
    issued = broker.issue("agt_1", "airline", ["search", "book"])
    assert issued.token.startswith("atk_")
    assert store.get(issued.token) is None
    assert store.get(token_id_for(issued.token)) is issued.record
    assert broker.authorize(issued.token, "airline", "search").agent_id == "agt_1"


@pytest.mark.parametrize(
    "token_kwargs,use,rule",
    [
        ({}, ("card", "search"), "connector_mismatch"),
        ({}, ("airline", "charge"), "scope_missing"),
    ],
)
def test_denials(token_kwargs, use, rule):
    broker = Broker()
    issued = broker.issue("agt_1", "airline", ["search"], **token_kwargs)
    with pytest.raises(AccessDenied) as exc:
        broker.authorize(issued.token, *use)
    assert exc.value.rule == rule


def test_unknown_token_denied():
    with pytest.raises(AccessDenied) as exc:
        Broker().authorize("atk_nope", "airline", "search")
    assert exc.value.rule == "token_unknown"


def test_expiry():
    clock = Clock()
    broker = Broker(clock=clock)
    issued = broker.issue("agt_1", "airline", ["search"], ttl=timedelta(minutes=5))
    broker.authorize(issued.token, "airline", "search")
    clock.now += timedelta(minutes=5)
    with pytest.raises(AccessDenied) as exc:
        broker.authorize(issued.token, "airline", "search")
    assert exc.value.rule == "token_expired"


def test_revocation_takes_effect_immediately_and_is_idempotent():
    broker = Broker()
    issued = broker.issue("agt_1", "airline", ["search"])
    assert broker.revoke(issued.token) is True
    assert broker.revoke(issued.token) is True
    with pytest.raises(AccessDenied) as exc:
        broker.authorize(issued.token, "airline", "search")
    assert exc.value.rule == "token_revoked"
    assert broker.revoke("atk_unknown") is False


def test_connectors_are_labeled_simulated_and_audited():
    broker = Broker()
    airline = broker.issue("agt_1", "airline", ["search", "book"])
    card = broker.issue("agt_1", "card", ["charge"])
    agentreplay.init(api_key="k", project_id="p")

    flights = AirlineConnector(broker, airline.token).search_flights("DEL", "BOM", "2026-11-07")
    booking = AirlineConnector(broker, airline.token).book_flight(flights[0]["flight"], flights[0]["price_inr"])
    charge = CardConnector(broker, card.token).charge(5900, "flight")
    assert booking["simulated"] and charge["simulated"]
    assert AirlineConnector.simulated and CardConnector.simulated

    spans = agentreplay.get_recorded_spans()
    assert [s.type for s in spans] == ["policy"] * 3
    assert spans[0].name == "broker.airline.search"
    assert "token" not in str(spans[0].input) and airline.token not in str(spans[0].output)


def test_denied_use_is_audited_before_raising():
    broker = Broker()
    issued = broker.issue("agt_1", "airline", ["search"])
    broker.revoke(issued.token)
    agentreplay.init(api_key="k", project_id="p")
    with pytest.raises(AccessDenied):
        AirlineConnector(broker, issued.token).search_flights("DEL", "BOM", "d")
    span = agentreplay.get_recorded_spans()[0]
    assert span.output["decision"] == "deny" and span.output["rule"] == "token_revoked"


def test_register_connector_validates_scopes_and_prevents_duplicates():
    conn = ReferenceConnector(name="payments", scopes=("charge", "refund"))
    broker = Broker(connectors=[conn])
    assert broker.get_connector("payments") is conn
    assert broker.list_connectors() == (conn,)

    with pytest.raises(ValueError):
        broker.register(ReferenceConnector(name="payments", scopes=("charge",)))
    with pytest.raises(ValueError):
        broker.issue("agt_1", "payments", [])
    with pytest.raises(ValueError):
        broker.issue("agt_1", "payments", ["wire_transfer"])

    issued = broker.issue("agt_1", "payments", ["charge"])
    assert issued.record.scopes == ["charge"]


def test_reference_connector_real_revocation_and_audit_hooks():
    clock = Clock()
    events: list[ConnectorAuditEvent] = []
    backend = InMemoryCredentialBackend()
    conn = ReferenceConnector(name="vault", scopes=("read", "write"), backend=backend, clock=clock)
    broker = Broker(clock=clock, connectors=[conn], audit_hooks=[events.append])

    issued = broker.issue("agt_1", "vault", ["read"])
    cred = backend.get(issued.record.id)
    assert cred is not None and cred.active is True

    res = conn.execute(broker, issued.token, "read", {"key": "k1"})
    assert res["ok"] is True
    assert res["simulated"] is False
    assert res["credential_id"] == cred.credential_id

    assert broker.revoke(issued.token) is True
    assert broker.revoke(issued.token) is True
    cred_after = backend.get(issued.record.id)
    assert cred_after is not None and cred_after.active is False and cred_after.revoked_at == clock.now

    with pytest.raises(AccessDenied) as exc:
        conn.execute(broker, issued.token, "read")
    assert exc.value.rule == "token_revoked"

    assert [e.action for e in events] == ["issue", "authorize", "revoke", "revoke", "authorize"]
    assert all(e.simulated is False for e in events)
    assert all(issued.token not in str(e) for e in events)
    assert len(conn.audit_log) == len(events)


def test_reference_connector_denies_if_downstream_credential_revoked_directly():
    clock = Clock()
    backend = InMemoryCredentialBackend()
    conn = ReferenceConnector(name="vault", scopes=("read",), backend=backend, clock=clock)
    broker = Broker(clock=clock, connectors=[conn])

    issued = broker.issue("agt_1", "vault", ["read"])
    # Simulate an out-of-band revocation directly on the downstream backend.
    assert backend.revoke(issued.record.id, clock.now) is True

    with pytest.raises(AccessDenied) as exc:
        conn.execute(broker, issued.token, "read")
    assert exc.value.rule == "connector_revoked"


def test_http_credential_backend_roundtrip():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/credentials":
            return httpx.Response(201, json={"credential_id": "cred_http_1"})
        if request.method == "POST" and request.url.path.endswith("/revoke"):
            return httpx.Response(200, json={"revoked": True})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    backend = HttpCredentialBackend("https://api.example.test", http_client=http)
    conn = ReferenceConnector(name="cloud", scopes=("deploy",), backend=backend)
    broker = Broker(connectors=[conn])

    issued = broker.issue("agt_1", "cloud", ["deploy"])
    out = conn.execute(broker, issued.token, "deploy")
    assert out["credential_id"] == "cred_http_1"
    assert broker.revoke(issued.token) is True
    assert calls == [
        ("POST", "/credentials"),
        ("POST", f"/credentials/{issued.record.id}/revoke"),
    ]


def test_conformance_kit_passes_for_reference_and_custom_connectors():
    report = assert_connector_conforms(
        lambda: ReferenceConnector(name="ref_test", scopes=("read", "write")),
        sample_action=lambda b, c, tok, scope: c.execute(b, tok, scope, {"ping": True}),
    )
    assert report.connector_name == "ref_test"
    assert report.simulated is False
    assert "revocation_and_idempotency" in report.checks_passed

    class CustomThirdPartyConnector(BaseConnector):
        name = "custom_third_party"
        scopes = ("ping",)
        simulated = False

        def __init__(self) -> None:
            self.active: set[str] = set()
            self.revoked: set[str] = set()

        def on_issue(self, record: TokenRecord) -> None:
            self.active.add(record.id)

        def on_revoke(self, record: TokenRecord) -> None:
            self.active.discard(record.id)
            self.revoked.add(record.id)

        def ping(self, broker: Broker, token: str) -> str:
            rec = broker.authorize(token, self.name, "ping")
            if rec.id in self.revoked or rec.id not in self.active:
                raise AccessDenied("connector_revoked", "revoked")
            return "pong"

    assert isinstance(CustomThirdPartyConnector(), Connector)
    custom_report = assert_connector_conforms(
        CustomThirdPartyConnector,
        sample_action=lambda b, c, tok, _scope: c.ping(b, tok),
    )
    assert custom_report.connector_name == "custom_third_party"


def test_builtin_sandbox_connectors_satisfy_protocol():
    broker = Broker()
    airline = AirlineConnector(broker, "atk_dummy")
    card = CardConnector(broker, "atk_dummy")
    assert isinstance(airline, Connector) and airline.simulated is True
    assert isinstance(card, Connector) and card.simulated is True
    assert set(airline.scopes) == {"search", "book"}
    assert set(card.scopes) == {"charge"}
