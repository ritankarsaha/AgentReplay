"""One-call onboarding for any agent: identity, signed scope manifest, enforcement.

    import agentreplay
    from controlplane.onboard import govern

    agentreplay.init()
    governed = govern(
        "support-bot",
        allowed_tools=["lookup_order", "issue_refund"],
        constraints={"max_tool_calls_per_task": 20, "max_spend_inr": 5000},
        bindings={"issue_refund": ToolBinding(amount_arg="amount_inr")},
    )
    # every @agentreplay.tool call is now checked against the signed manifest;
    # a violation is denied, recorded, halts the run, and lowers the agent's trust score.

What it does, idempotently (safe to call on every process start):
  1. loads this agent's Ed25519 key from `~/.agentreplay/agents/<name>.json`
     (generated on first use, mode 0600 on Unix or user-profile ACLs on Windows;
     the PRIVATE key never leaves the machine);
  2. registers the public key with your project;
  3. publishes a new signed manifest version only when the tools/constraints
     changed (or the current one is about to expire), otherwise reuses it;
  4. installs a `ScopeGuard` (+ `Monitor`) as the process-wide tool guard, with live
     revocation checks and a trust-score refresh after any violation.

`allowed_tools` must use the names the SDK records: a function's `__qualname__`
(`ping`, or `Class.method`) or the `name=` given to `@agentreplay.tool(name=...)`; for
LangChain/CrewAI tools, the tool's `.name`. A wrong name just denies the call.

Guard errors fail closed. Enforcement only covers tools wrapped with
`@agentreplay.tool` (or auto-wrapped LangChain/CrewAI tools): a tool the SDK
can't see can't be stopped.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import agentreplay

from .client import DEFAULT_ENDPOINT, ControlPlaneClient, trust_refresher
from .govern import (
    AlertChannel,
    AlertRoute,
    KeyPair,
    Monitor,
    RetryPolicy,
    ScopeGuard,
    ScopeManifest,
    ToolBinding,
    sign_manifest,
)
from .govern.identity import DEFAULT_TTL, agent_id_for

RENEW_WINDOW = timedelta(days=2)
KEY_ENV = "AGENTREPLAY_AGENT_PRIVATE_KEY"


class OnboardingError(Exception):
    pass


def keys_dir() -> Path:
    base = os.environ.get("AGENTREPLAY_HOME") or str(Path.home() / ".agentreplay")
    return Path(base) / "agents"


def _derive_public(private_key: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from .govern.identity import _b64, _unb64

    private = Ed25519PrivateKey.from_private_bytes(_unb64(private_key))
    return _b64(private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def load_or_create_keypair(name: str, *, directory: Optional[Path] = None) -> KeyPair:
    """The agent's keypair: from $AGENTREPLAY_AGENT_PRIVATE_KEY, else a 0600 file, else newly generated."""
    env_key = os.environ.get(KEY_ENV)
    if env_key:
        return KeyPair(private_key=env_key, public_key=_derive_public(env_key))
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name) or "agent"
    path = (directory or keys_dir()) / f"{safe}.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return KeyPair(private_key=data["private_key"], public_key=data["public_key"])
    from .govern import generate_keypair

    pair = generate_keypair()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"name": name, "private_key": pair.private_key, "public_key": pair.public_key}, fh)
    return pair


@dataclass
class GovernedAgent:
    name: str
    agent_id: str
    manifest: ScopeManifest
    guard: ScopeGuard
    monitor: Monitor
    client: ControlPlaneClient
    published: bool  # False when an existing manifest was reused

    def close(self) -> None:
        """Remove the process-wide guard (tools run unguarded again)."""
        if agentreplay.get_tool_guard() is self.guard:
            agentreplay.set_tool_guard(None)


def _same_scope(manifest: ScopeManifest, tools: Sequence[str], constraints: Dict[str, Any]) -> bool:
    return sorted(manifest.allowed_tools) == sorted(set(tools)) and manifest.constraints == constraints


def _usable(manifest: ScopeManifest, now: datetime) -> bool:
    if manifest.expires_at is None:
        return True
    expires = datetime.fromisoformat(manifest.expires_at.replace("Z", "+00:00"))
    return expires - now > RENEW_WINDOW


def ensure_manifest(
    client: ControlPlaneClient,
    keypair: KeyPair,
    *,
    allowed_tools: Sequence[str],
    constraints: Dict[str, Any],
    ttl: Optional[timedelta] = DEFAULT_TTL,
    now: Optional[datetime] = None,
) -> "tuple[ScopeManifest, bool]":
    now = now or datetime.now(timezone.utc)
    current = client.current_manifest(keypair.agent_id)
    if current is not None and _same_scope(current, allowed_tools, constraints) and _usable(current, now):
        return current, False
    versions = [int(m["version"]) for m in client.list_manifests(keypair.agent_id)]
    manifest = sign_manifest(
        keypair,
        allowed_tools=list(allowed_tools),
        constraints=constraints,
        version=(max(versions) + 1) if versions else 1,
        ttl=ttl,
        issued_at=now,
    )
    client.publish_manifest(manifest)
    return manifest, True


def govern(
    name: str,
    *,
    allowed_tools: Sequence[str],
    constraints: Optional[Dict[str, Any]] = None,
    bindings: Optional[Dict[str, ToolBinding]] = None,
    arg_names: Optional[Dict[str, Sequence[str]]] = None,
    api_key: Optional[str] = None,
    endpoint: Optional[str] = None,
    webhook_url: Optional[str] = None,
    channels: Optional[List[AlertChannel]] = None,
    routes: Optional[List[AlertRoute]] = None,
    retry_policy: Optional[RetryPolicy] = None,
    severity: str = "high",
    ttl: Optional[timedelta] = DEFAULT_TTL,
    keypair: Optional[KeyPair] = None,
    client: Optional[ControlPlaneClient] = None,
    install: bool = True,
) -> GovernedAgent:
    """Register `name`, publish its signed scope manifest, and enforce it on every guarded tool call."""
    if not allowed_tools:
        raise OnboardingError("allowed_tools is empty: an agent with no allowed tools could do nothing")
    key = api_key or os.environ.get("AGENTREPLAY_API_KEY")
    if client is None:
        if not key:
            raise OnboardingError("set AGENTREPLAY_API_KEY (or pass api_key=) to register the agent")
        client = ControlPlaneClient(key, endpoint or os.environ.get("AGENTREPLAY_ENDPOINT", DEFAULT_ENDPOINT))

    pair = keypair or load_or_create_keypair(name)
    client.register_agent(name, pair.public_key)
    manifest, published = ensure_manifest(
        client, pair, allowed_tools=allowed_tools, constraints=dict(constraints or {}), ttl=ttl
    )

    monitor = Monitor(
        webhook_url=webhook_url,
        channels=channels,
        routes=routes,
        retry_policy=retry_policy,
        severity=severity,
    )
    guard = ScopeGuard(
        manifest,
        pair.public_key,
        bindings=bindings,
        arg_names=arg_names,
        is_revoked=client.revocation_check(pair.agent_id, manifest.version),
        monitor=monitor,
    )
    monitor.after_halt.append(trust_refresher(client, guard, agentreplay.get_run_id))
    if install:
        agentreplay.set_tool_guard(guard)
    return GovernedAgent(
        name=name,
        agent_id=agent_id_for(pair.public_key),
        manifest=manifest,
        guard=guard,
        monitor=monitor,
        client=client,
        published=published,
    )
