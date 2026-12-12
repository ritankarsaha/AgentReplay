"""Access broker with pluggable connectors.

Issues scoped, revocable tokens for connectors. Built-in sandbox connectors
(`airline`, `card`) are simulated; third-party connectors implement the
`Connector` protocol with real issuance, revocation, and audit hooks.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Collection, Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

import httpx

from agentreplay.guard import GuardDecision, emit_span

DEFAULT_TOKEN_TTL = timedelta(hours=1)
TOKEN_PREFIX = "atk_"


class AccessDenied(Exception):
    def __init__(self, rule: str, reason: str) -> None:
        self.rule = rule
        self.reason = reason
        super().__init__(f"access denied [{rule}]: {reason}")


@dataclass
class TokenRecord:
    id: str
    agent_id: str
    connector: str
    scopes: List[str]
    issued_at: datetime
    expires_at: Optional[datetime]
    revoked_at: Optional[datetime] = None


@dataclass(frozen=True)
class IssuedToken:
    token: str
    record: TokenRecord


@dataclass(frozen=True)
class ConnectorAuditEvent:
    """Structured audit event emitted by the broker. Never contains raw bearer secrets."""

    action: str  # "issue" | "authorize" | "revoke" | "execute"
    connector: str
    token_id: str
    agent_id: Optional[str]
    allowed: bool
    simulated: bool
    timestamp: datetime
    scope: Optional[str] = None
    scopes: Tuple[str, ...] = ()
    rule: Optional[str] = None
    reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


AuditHook = Callable[[ConnectorAuditEvent], None]


@runtime_checkable
class Connector(Protocol):
    """Pluggable connector interface for the access-token broker.

    Third-party connectors (cloud APIs, payment rails, internal services)
    implement this protocol and register with `Broker.register(...)`.
    """

    name: str
    scopes: Collection[str]
    simulated: bool

    def on_issue(self, record: TokenRecord) -> None:
        """Called when the broker issues a token for this connector."""
        ...

    def on_revoke(self, record: TokenRecord) -> None:
        """Called when the broker revokes a token (must be idempotent)."""
        ...

    def on_audit(self, event: ConnectorAuditEvent) -> None:
        """Called for broker lifecycle and authorization events."""
        ...


class BaseConnector:
    """Convenience base class implementing default no-op lifecycle hooks."""

    name: str = ""
    scopes: Collection[str] = ()
    simulated: bool = False

    def on_issue(self, record: TokenRecord) -> None:
        return None

    def on_revoke(self, record: TokenRecord) -> None:
        return None

    def on_audit(self, event: ConnectorAuditEvent) -> None:
        return None


class TokenStore(Protocol):
    def put(self, record: TokenRecord) -> None: ...
    def get(self, token_id: str) -> Optional[TokenRecord]: ...
    def revoke(self, token_id: str, at: datetime) -> bool: ...


class InMemoryTokenStore:
    def __init__(self) -> None:
        self._rows: Dict[str, TokenRecord] = {}

    def put(self, record: TokenRecord) -> None:
        self._rows[record.id] = record

    def get(self, token_id: str) -> Optional[TokenRecord]:
        return self._rows.get(token_id)

    def revoke(self, token_id: str, at: datetime) -> bool:
        row = self._rows.get(token_id)
        if row is None:
            return False
        if row.revoked_at is None:
            row.revoked_at = at
        return True


def token_id_for(token: str) -> str:
    """Only the hash is stored; the bearer secret is shown once at issuance."""
    return hashlib.sha256(token.encode()).hexdigest()


class Broker:
    def __init__(
        self,
        store: Optional[TokenStore] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        connectors: Optional[Sequence[Connector]] = None,
        audit_hooks: Optional[Sequence[AuditHook]] = None,
    ) -> None:
        self.store = store or InMemoryTokenStore()
        self._clock = clock
        self._connectors: Dict[str, Connector] = {}
        self._audit_hooks: List[AuditHook] = list(audit_hooks or [])
        for connector in connectors or ():
            self.register(connector)

    def register(self, connector: Connector) -> None:
        """Register a pluggable connector with the broker."""
        if not isinstance(connector, Connector):
            raise TypeError("connector must implement the Connector protocol")
        name = getattr(connector, "name", "")
        if not isinstance(name, str) or not name.strip() or any(ch.isspace() for ch in name):
            raise ValueError("connector.name must be a non-empty string without whitespace")
        scopes = list(connector.scopes)
        if not scopes or any(not isinstance(s, str) or not s.strip() for s in scopes):
            raise ValueError("connector.scopes must be a non-empty collection of non-empty strings")
        if not isinstance(connector.simulated, bool):
            raise ValueError("connector.simulated must be a bool")
        if name in self._connectors:
            raise ValueError(f"connector '{name}' is already registered")
        self._connectors[name] = connector

    def get_connector(self, name: str) -> Optional[Connector]:
        return self._connectors.get(name)

    def list_connectors(self) -> Tuple[Connector, ...]:
        return tuple(self._connectors.values())

    def add_audit_hook(self, hook: AuditHook) -> None:
        self._audit_hooks.append(hook)

    def _emit_audit(self, conn: Optional[Connector], event: ConnectorAuditEvent) -> None:
        if conn is not None:
            conn.on_audit(event)
        for hook in self._audit_hooks:
            hook(event)

    def issue(
        self,
        agent_id: str,
        connector: str,
        scopes: List[str],
        ttl: Optional[timedelta] = DEFAULT_TOKEN_TTL,
    ) -> IssuedToken:
        conn = self._connectors.get(connector)
        normalized_scopes = sorted(set(scopes))
        if conn is not None:
            if not normalized_scopes:
                raise ValueError("at least one scope is required")
            allowed_scopes = set(conn.scopes)
            unknown = [s for s in normalized_scopes if s not in allowed_scopes]
            if unknown:
                raise ValueError(f"unsupported scopes for connector '{connector}': {unknown}")

        token = TOKEN_PREFIX + secrets.token_urlsafe(24)
        now = self._clock()
        record = TokenRecord(
            id=token_id_for(token),
            agent_id=agent_id,
            connector=connector,
            scopes=normalized_scopes,
            issued_at=now,
            expires_at=now + ttl if ttl is not None else None,
        )
        if conn is not None:
            conn.on_issue(record)
        self.store.put(record)
        self._emit_audit(
            conn,
            ConnectorAuditEvent(
                action="issue",
                connector=connector,
                token_id=record.id,
                agent_id=agent_id,
                scopes=tuple(record.scopes),
                allowed=True,
                simulated=conn.simulated if conn is not None else True,
                timestamp=now,
            ),
        )
        return IssuedToken(token=token, record=record)

    def revoke(self, token: str) -> bool:
        token_id = token_id_for(token)
        now = self._clock()
        record = self.store.get(token_id)
        revoked = self.store.revoke(token_id, now)
        if revoked and record is not None:
            updated = self.store.get(token_id) or record
            if updated.revoked_at is None:
                updated = TokenRecord(
                    id=updated.id,
                    agent_id=updated.agent_id,
                    connector=updated.connector,
                    scopes=list(updated.scopes),
                    issued_at=updated.issued_at,
                    expires_at=updated.expires_at,
                    revoked_at=now,
                )
            conn = self._connectors.get(updated.connector)
            if conn is not None:
                conn.on_revoke(updated)
            self._emit_audit(
                conn,
                ConnectorAuditEvent(
                    action="revoke",
                    connector=updated.connector,
                    token_id=updated.id,
                    agent_id=updated.agent_id,
                    scopes=tuple(updated.scopes),
                    allowed=True,
                    simulated=conn.simulated if conn is not None else True,
                    timestamp=now,
                ),
            )
        return revoked

    def authorize(self, token: str, connector: str, scope: str) -> TokenRecord:
        """Check a token for one use; records a `policy` span; raises `AccessDenied`."""
        name = f"broker.{connector}.{scope}"
        token_id = token_id_for(token)
        record = self.store.get(token_id)
        conn = self._connectors.get(connector)
        simulated = conn.simulated if conn is not None else True
        decision = self._decide(record, connector, scope)
        details: Dict[str, Any] = dict(decision.details)
        details["simulated"] = simulated
        if record is not None:
            details.update(agent_id=record.agent_id, token_id=record.id[:12])
        emit_span(
            "policy",
            name,
            {"connector": connector, "scope": scope},
            GuardDecision(decision.allowed, decision.rule, decision.reason, details).to_dict(),
        )
        self._emit_audit(
            conn,
            ConnectorAuditEvent(
                action="authorize",
                connector=connector,
                token_id=token_id,
                agent_id=record.agent_id if record is not None else None,
                scope=scope,
                allowed=decision.allowed,
                rule=decision.rule,
                reason=decision.reason,
                simulated=simulated,
                timestamp=self._clock(),
            ),
        )
        if not decision.allowed:
            raise AccessDenied(decision.rule, decision.reason)
        assert record is not None
        return record

    def _decide(self, record: Optional[TokenRecord], connector: str, scope: str) -> GuardDecision:
        if record is None:
            return GuardDecision(False, "token_unknown", "token is not recognized")
        if record.revoked_at is not None:
            return GuardDecision(False, "token_revoked", "token was revoked")
        if record.expires_at is not None and self._clock() >= record.expires_at:
            return GuardDecision(False, "token_expired", "token has expired")
        if record.connector != connector:
            return GuardDecision(False, "connector_mismatch", f"token is not valid for '{connector}'")
        if scope not in record.scopes:
            return GuardDecision(False, "scope_missing", f"token lacks scope '{scope}'")
        return GuardDecision(True, "allowed", "token valid")


@dataclass
class DownstreamCredential:
    """Downstream credential state managed by a connector backend."""

    credential_id: str
    token_id: str
    agent_id: str
    scopes: Tuple[str, ...]
    issued_at: datetime
    revoked_at: Optional[datetime] = None
    active: bool = True


@runtime_checkable
class CredentialBackend(Protocol):
    """Backend interface for connectors that manage real downstream credentials."""

    def provision(self, record: TokenRecord) -> DownstreamCredential: ...
    def revoke(self, token_id: str, at: datetime) -> bool: ...
    def get(self, token_id: str) -> Optional[DownstreamCredential]: ...


class InMemoryCredentialBackend:
    """In-memory downstream credential store with monotonic, idempotent revocation."""

    def __init__(self) -> None:
        self._credentials: Dict[str, DownstreamCredential] = {}

    def provision(self, record: TokenRecord) -> DownstreamCredential:
        existing = self._credentials.get(record.id)
        if existing is not None and not existing.active:
            raise ValueError("cannot re-provision a revoked credential")
        cred = DownstreamCredential(
            credential_id="cred_" + secrets.token_urlsafe(12),
            token_id=record.id,
            agent_id=record.agent_id,
            scopes=tuple(record.scopes),
            issued_at=record.issued_at,
        )
        self._credentials[record.id] = cred
        return cred

    def revoke(self, token_id: str, at: datetime) -> bool:
        cred = self._credentials.get(token_id)
        if cred is None:
            return False
        if cred.active:
            cred.active = False
            cred.revoked_at = at
        return True

    def get(self, token_id: str) -> Optional[DownstreamCredential]:
        return self._credentials.get(token_id)


class HttpCredentialBackend:
    """HTTP-backed credential lifecycle for external services (e.g. cloud APIs, payment rails)."""

    def __init__(
        self,
        base_url: str,
        *,
        http_client: Optional[httpx.Client] = None,
        timeout_s: float = 3.0,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        self.base_url = base_url.rstrip("/")
        self._http = http_client
        self._timeout_s = timeout_s
        self._cache: Dict[str, DownstreamCredential] = {}

    def _client(self) -> Tuple[httpx.Client, bool]:
        if self._http is not None:
            return self._http, False
        return httpx.Client(timeout=self._timeout_s), True

    def provision(self, record: TokenRecord) -> DownstreamCredential:
        client, owns = self._client()
        try:
            resp = client.post(
                f"{self.base_url}/credentials",
                json={
                    "token_id": record.id,
                    "agent_id": record.agent_id,
                    "connector": record.connector,
                    "scopes": record.scopes,
                    "expires_at": record.expires_at.isoformat() if record.expires_at else None,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        finally:
            if owns:
                client.close()
        cred = DownstreamCredential(
            credential_id=data["credential_id"],
            token_id=record.id,
            agent_id=record.agent_id,
            scopes=tuple(record.scopes),
            issued_at=record.issued_at,
        )
        self._cache[record.id] = cred
        return cred

    def revoke(self, token_id: str, at: datetime) -> bool:
        client, owns = self._client()
        try:
            resp = client.post(
                f"{self.base_url}/credentials/{token_id}/revoke",
                json={"revoked_at": at.isoformat()},
            )
            if resp.status_code == 404:
                return False
            resp.raise_for_status()
        finally:
            if owns:
                client.close()
        cred = self._cache.get(token_id)
        if cred is not None and cred.active:
            cred.active = False
            cred.revoked_at = at
        return True

    def get(self, token_id: str) -> Optional[DownstreamCredential]:
        return self._cache.get(token_id)


class ReferenceConnector(BaseConnector):
    """Reference pluggable connector with real downstream revocation semantics.

    Unlike the simulated `airline` and `card` connectors, `ReferenceConnector`
    provisions and revokes downstream credentials in a `CredentialBackend`
    and enforces revocation at execution time even if the token store and
    downstream backend diverge.
    """

    simulated = False

    def __init__(
        self,
        name: str = "reference",
        scopes: Sequence[str] = ("read", "write"),
        *,
        backend: Optional[CredentialBackend] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        handler: Optional[Callable[[str, Dict[str, Any], DownstreamCredential], Dict[str, Any]]] = None,
    ) -> None:
        self.name = name
        self.scopes = tuple(scopes)
        self.backend: CredentialBackend = backend or InMemoryCredentialBackend()
        self._clock = clock
        self._handler = handler
        self.audit_log: List[ConnectorAuditEvent] = []

    def on_issue(self, record: TokenRecord) -> None:
        self.backend.provision(record)

    def on_revoke(self, record: TokenRecord) -> None:
        revoked_at = record.revoked_at or self._clock()
        self.backend.revoke(record.id, revoked_at)

    def on_audit(self, event: ConnectorAuditEvent) -> None:
        self.audit_log.append(event)

    def execute(
        self,
        broker: Broker,
        token: str,
        scope: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        record = broker.authorize(token, self.name, scope)
        cred = self.backend.get(record.id)
        if cred is None or not cred.active or cred.revoked_at is not None:
            raise AccessDenied("connector_revoked", "downstream credential is revoked or missing")
        if scope not in cred.scopes:
            raise AccessDenied("scope_missing", f"downstream credential lacks scope '{scope}'")
        data = dict(payload or {})
        if self._handler is not None:
            return self._handler(scope, data, cred)
        return {
            "ok": True,
            "connector": self.name,
            "scope": scope,
            "credential_id": cred.credential_id,
            "simulated": self.simulated,
            "payload": data,
        }


class AirlineConnector(BaseConnector):
    """Simulated airline API. Deterministic fake data; not a real integration."""

    name = "airline"
    scopes = ("search", "book")
    simulated = True

    def __init__(self, broker: Broker, token: str) -> None:
        self._broker = broker
        self._token = token

    def search_flights(self, origin: str, destination: str, date: str) -> List[dict]:
        self._broker.authorize(self._token, self.name, "search")
        return [
            {"flight": f"SIM-{origin}{destination}-1", "date": date, "price_inr": 5900},
            {"flight": f"SIM-{origin}{destination}-2", "date": date, "price_inr": 6400},
        ]

    def book_flight(self, flight: str, price_inr: float) -> dict:
        self._broker.authorize(self._token, self.name, "book")
        return {"pnr": "SIM" + hashlib.sha256(flight.encode()).hexdigest()[:6].upper(), "flight": flight, "price_inr": price_inr, "simulated": True}


class CardConnector(BaseConnector):
    """Simulated card network. No real payment rails."""

    name = "card"
    scopes = ("charge",)
    simulated = True

    def __init__(self, broker: Broker, token: str) -> None:
        self._broker = broker
        self._token = token

    def charge(self, amount_inr: float, memo: str = "") -> dict:
        self._broker.authorize(self._token, self.name, "charge")
        return {"charge_id": "SIMCH-" + hashlib.sha256(f"{amount_inr}{memo}".encode()).hexdigest()[:8], "amount_inr": amount_inr, "simulated": True}
