# Pluggable Connectors for the Access-Token Broker

The access-token broker (`controlplane.govern.broker.Broker`) issues scoped,
time-limited, revocable bearer tokens (`atk_...`) for external services.
Built-in connectors (`airline`, `card`) are simulated sandboxes; third-party
developers can plug in real connectors (cloud APIs, payment rails, internal
services) without modifying core code by implementing the `Connector` protocol.

## The `Connector` Protocol

A connector implements `controlplane.govern.broker.Connector` (or subclasses
`BaseConnector` for default no-op hooks):

```python
from typing import Collection, Protocol
from controlplane.govern.broker import ConnectorAuditEvent, TokenRecord

class Connector(Protocol):
    name: str
    scopes: Collection[str]
    simulated: bool

    def on_issue(self, record: TokenRecord) -> None: ...
    def on_revoke(self, record: TokenRecord) -> None: ...
    def on_audit(self, event: ConnectorAuditEvent) -> None: ...
```

| Attribute / Hook | Contract |
|---|---|
| `name` | Unique, non-empty identifier without whitespace (e.g. `"stripe"`, `"github"`). |
| `scopes` | Non-empty collection of allowed scope strings. `Broker.issue()` rejects empty or undeclared scopes when the connector is registered. |
| `simulated` | `False` for real integrations; `True` for sandbox/mock connectors so the UI and audit spans visibly label them as simulated. |
| `on_issue(record)` | Called before the token hash is persisted. Provision downstream credentials or session state here; raising aborts issuance. |
| `on_revoke(record)` | Called when `Broker.revoke(token)` revokes a token. **Must be idempotent** and monotonic (a revoked token cannot be re-activated). |
| `on_audit(event)` | Receives `ConnectorAuditEvent` for `issue`, `authorize`, and `revoke` actions. Raw bearer tokens (`atk_...`) are never included. |

## Writing a Connector with Real Revocation Semantics

The broker checks its `TokenStore` on every `authorize()` call, and your
connector should also enforce revocation in its own downstream backend so
revoked credentials cannot be used even out-of-band.

```python
from datetime import datetime, timezone
from typing import Dict, Optional
from controlplane.govern import (
    AccessDenied,
    BaseConnector,
    Broker,
    ConnectorAuditEvent,
    TokenRecord,
)


class PaymentsConnector(BaseConnector):
    name = "payments"
    scopes = ("charge", "refund")
    simulated = False

    def __init__(self) -> None:
        self._active: Dict[str, TokenRecord] = {}
        self._revoked: set[str] = set()
        self.events: list[ConnectorAuditEvent] = []

    def on_issue(self, record: TokenRecord) -> None:
        if record.id in self._revoked:
            raise ValueError("cannot re-issue a revoked token id")
        self._active[record.id] = record

    def on_revoke(self, record: TokenRecord) -> None:
        # Idempotent: safe to call multiple times.
        self._active.pop(record.id, None)
        self._revoked.add(record.id)

    def on_audit(self, event: ConnectorAuditEvent) -> None:
        self.events.append(event)

    def charge(self, broker: Broker, token: str, amount_cents: int) -> dict:
        record = broker.authorize(token, self.name, "charge")
        if record.id in self._revoked or record.id not in self._active:
            raise AccessDenied("connector_revoked", "downstream credential was revoked")
        return {"ok": True, "amount_cents": amount_cents, "simulated": self.simulated}
```

### Using `ReferenceConnector` and `HttpCredentialBackend`

For services that expose an HTTP credential API, `controlplane.govern` ships
`ReferenceConnector` and `HttpCredentialBackend`:

```python
from controlplane.govern import Broker, HttpCredentialBackend, ReferenceConnector

backend = HttpCredentialBackend("https://credentials.internal.example")
connector = ReferenceConnector(name="internal_api", scopes=("read", "write"), backend=backend)

broker = Broker(connectors=[connector])
issued = broker.issue("agt_123", "internal_api", ["read"])
result = connector.execute(broker, issued.token, "read", {"resource": "orders"})
broker.revoke(issued.token)  # revokes in TokenStore AND calls POST /credentials/{token_id}/revoke
```

`HttpCredentialBackend` calls:
- `POST {base_url}/credentials` with `{token_id, agent_id, connector, scopes, expires_at}` on `on_issue`, expecting `{"credential_id": "..."}`.
- `POST {base_url}/credentials/{token_id}/revoke` with `{"revoked_at": "..."}` on `on_revoke`.

## Registering Audit Hooks

You can attach global audit hooks to `Broker` in addition to per-connector
`on_audit` handlers:

```python
broker = Broker(
    connectors=[PaymentsConnector()],
    audit_hooks=[lambda event: print(event.action, event.connector, event.allowed)],
)
```

Every `ConnectorAuditEvent` carries `action`, `connector`, `token_id` (SHA-256
hex digest), `agent_id`, `scope`/`scopes`, `allowed`, `rule`, `reason`,
`simulated`, and `timestamp`.

## Testing with the Conformance Test Kit

Run `assert_connector_conforms` from `controlplane.govern.conformance` in your
`pytest` suite to verify protocol compliance, scope enforcement, expiry,
idempotent revocation, audit hooks, and secret redaction:

```python
from controlplane.govern.conformance import assert_connector_conforms


def test_payments_connector_conforms():
    report = assert_connector_conforms(
        PaymentsConnector,
        sample_action=lambda broker, conn, token, _scope: conn.charge(broker, token, 500),
    )
    assert report.connector_name == "payments"
    assert report.simulated is False
```

## Sandbox vs. Real Connectors in the UI

Connectors with `simulated = True` (such as the built-in `airline` and `card`
connectors) are visibly badged as `sandbox connector` in the AgentReplay UI and
on emitted `policy` spans (`details.simulated = True`). Real third-party
connectors should set `simulated = False`.
