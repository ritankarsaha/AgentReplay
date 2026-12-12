"""Conformance test kit for pluggable broker connectors.

Third-party connector authors can import `assert_connector_conforms` in their
own test suite to verify protocol compliance, scope enforcement, expiry,
idempotent revocation, audit hooks, and secret redaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, List, Optional, Tuple

import agentreplay
from agentreplay.guard import Span

from .broker import AccessDenied, Broker, Connector, ConnectorAuditEvent


class _MutableClock:
    def __init__(self, start: Optional[datetime] = None) -> None:
        self.now = start or datetime(2026, 11, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now


@dataclass(frozen=True)
class ConformanceReport:
    connector_name: str
    simulated: bool
    scopes: Tuple[str, ...]
    checks_passed: Tuple[str, ...]


def _contains_secret(value: Any, secret: str) -> bool:
    return bool(secret) and secret in str(value)


def assert_connector_conforms(
    make_connector: Callable[[], Connector],
    *,
    sample_action: Optional[Callable[[Broker, Connector, str, str], Any]] = None,
) -> ConformanceReport:
    """Verify a connector implementation against the broker conformance suite.

    Parameters
    ----------
    make_connector:
        Zero-argument factory returning a fresh `Connector` instance.
    sample_action:
        Optional callback `(broker, connector, token, scope) -> Any` that
        exercises a real connector call using `token` and `scope`. When
        provided, the suite verifies it succeeds before revocation and raises
        `AccessDenied` after revocation.
    """
    passed: List[str] = []

    # 1. Protocol and metadata
    conn = make_connector()
    if not isinstance(conn, Connector):
        raise AssertionError("connector must satisfy the Connector protocol")
    if not isinstance(conn.name, str) or not conn.name.strip() or any(c.isspace() for c in conn.name):
        raise AssertionError("connector.name must be a non-empty string without whitespace")
    scopes = tuple(conn.scopes)
    if not scopes or any(not isinstance(s, str) or not s.strip() for s in scopes):
        raise AssertionError("connector.scopes must be a non-empty collection of non-empty strings")
    if not isinstance(conn.simulated, bool):
        raise AssertionError("connector.simulated must be a bool")
    passed.append("protocol_and_metadata")

    primary_scope = scopes[0]

    # 2. Registration and scope validation on issue
    clock = _MutableClock()
    events: List[ConnectorAuditEvent] = []
    broker = Broker(clock=clock, connectors=[conn], audit_hooks=[events.append])

    for bad_scopes in ([], ["__conformance_invalid_scope__"]):
        try:
            broker.issue("agt_conformance", conn.name, bad_scopes)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError when issuing invalid scopes {bad_scopes!r}")

    issued = broker.issue("agt_conformance", conn.name, [primary_scope])
    if not issued.token.startswith("atk_"):
        raise AssertionError("issued token must use the atk_ prefix")
    passed.append("scope_validation_on_issue")

    # 3. Authorization, scope isolation, and connector isolation
    agentreplay.init(api_key="conformance-k", project_id="conformance-p")
    record = broker.authorize(issued.token, conn.name, primary_scope)
    if record.agent_id != "agt_conformance":
        raise AssertionError("authorized record must preserve agent_id")

    if sample_action is not None:
        sample_action(broker, conn, issued.token, primary_scope)

    try:
        broker.authorize(issued.token, conn.name, "__conformance_missing_scope__")
    except AccessDenied as exc:
        if exc.rule != "scope_missing":
            raise AssertionError(f"expected rule 'scope_missing', got {exc.rule!r}")
    else:
        raise AssertionError("expected AccessDenied for ungranted scope")

    try:
        broker.authorize(issued.token, "__conformance_other_connector__", primary_scope)
    except AccessDenied as exc:
        if exc.rule != "connector_mismatch":
            raise AssertionError(f"expected rule 'connector_mismatch', got {exc.rule!r}")
    else:
        raise AssertionError("expected AccessDenied for wrong connector")
    passed.append("scope_and_connector_isolation")

    # 4. Revocation semantics and idempotency
    if broker.revoke(issued.token) is not True:
        raise AssertionError("first revoke() must return True")
    if broker.revoke(issued.token) is not True:
        raise AssertionError("second revoke() must be idempotent and return True")
    # Direct on_revoke idempotency check
    conn.on_revoke(issued.record)

    try:
        broker.authorize(issued.token, conn.name, primary_scope)
    except AccessDenied as exc:
        if exc.rule != "token_revoked":
            raise AssertionError(f"expected rule 'token_revoked', got {exc.rule!r}")
    else:
        raise AssertionError("revoked token must be denied")

    if sample_action is not None:
        try:
            sample_action(broker, conn, issued.token, primary_scope)
        except AccessDenied:
            pass
        else:
            raise AssertionError("sample_action must fail with AccessDenied after revocation")
    passed.append("revocation_and_idempotency")

    # 5. Expiry enforcement
    expiring = broker.issue("agt_conformance", conn.name, [primary_scope], ttl=timedelta(seconds=30))
    broker.authorize(expiring.token, conn.name, primary_scope)
    clock.now += timedelta(seconds=30)
    try:
        broker.authorize(expiring.token, conn.name, primary_scope)
    except AccessDenied as exc:
        if exc.rule != "token_expired":
            raise AssertionError(f"expected rule 'token_expired', got {exc.rule!r}")
    else:
        raise AssertionError("expired token must be denied")
    passed.append("expiry_enforcement")

    # 6. Audit hooks and secret redaction
    actions = {e.action for e in events}
    for expected in ("issue", "authorize", "revoke"):
        if expected not in actions:
            raise AssertionError(f"expected audit event action {expected!r}, got {actions!r}")
    for event in events:
        if event.connector == conn.name and event.simulated != conn.simulated:
            raise AssertionError("audit event simulated flag must match connector.simulated")
        if _contains_secret(event, issued.token) or _contains_secret(event, expiring.token):
            raise AssertionError("raw bearer token must never appear in ConnectorAuditEvent")

    spans: List[Span] = agentreplay.get_recorded_spans()
    for span in spans:
        if _contains_secret(span.input, issued.token) or _contains_secret(span.output, issued.token):
            raise AssertionError("raw bearer token must never appear in recorded spans")
        if _contains_secret(span.input, expiring.token) or _contains_secret(span.output, expiring.token):
            raise AssertionError("raw bearer token must never appear in recorded spans")
    passed.append("audit_hooks_and_redaction")

    return ConformanceReport(
        connector_name=conn.name,
        simulated=conn.simulated,
        scopes=scopes,
        checks_passed=tuple(passed),
    )
