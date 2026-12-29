"""Tool sandbox mode for replay (Issue #157).

By default, replay NEVER executes real tool code — every `@agentreplay.tool`
call is served from the recorded trace. This module provides the explicit,
opt-in machinery for running selected tools against a declared non-production
sandbox (test database, staging API) during replay while enforcing loud guards
against production endpoints and keeping sandbox recordings strictly separate
from production traces.
"""

from __future__ import annotations

import contextvars
import ipaddress
import json
import os
import re
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Optional, Tuple, Union
from urllib.parse import urlparse, urlunparse

from . import _state
from .config import DEFAULT_ENDPOINT, RedactFn
from .exceptions import ProductionEndpointError, SandboxConfigurationError
from .fingerprint import compute_fingerprint
from .redaction import redact_pii

SANDBOX_RECORDING_KIND = "agentreplay.sandbox_recording"
SANDBOX_RECORDING_VERSION = 1
SANDBOX_SPAN_TYPE = "sandbox_tool"

PRODUCTION_ENV_VALUES: FrozenSet[str] = frozenset(
    {"prod", "production", "prd", "live", "release", "mainnet"}
)

ENV_INDICATOR_VARS: Tuple[str, ...] = (
    "AGENTREPLAY_ENVIRONMENT",
    "APP_ENV",
    "ENV",
    "ENVIRONMENT",
    "NODE_ENV",
    "FLASK_ENV",
    "RAILS_ENV",
    "DJANGO_ENV",
    "DEPLOY_ENV",
)

PRODUCTION_HOST_TOKENS: FrozenSet[str] = frozenset(
    {"prod", "production", "prd", "live", "mainnet"}
)

SANDBOX_INDICATOR_TOKENS: FrozenSet[str] = frozenset(
    {
        "sandbox",
        "staging",
        "stage",
        "stg",
        "test",
        "testing",
        "dev",
        "development",
        "local",
        "qa",
        "uat",
        "mock",
        "sim",
        "preview",
        "ephemeral",
    }
)

SANDBOX_INDICATOR_TLDS: Tuple[str, ...] = (".local", ".internal", ".test", ".localhost", ".example")

ALLOWED_SCHEMES: FrozenSet[str] = frozenset(
    {
        "http",
        "https",
        "ws",
        "wss",
        "postgres",
        "postgresql",
        "mysql",
        "sqlite",
        "redis",
        "rediss",
        "mongodb",
        "mongodb+srv",
        "amqp",
        "amqps",
        "grpc",
        "grpcs",
    }
)

BLOCKED_METADATA_HOSTS: FrozenSet[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata",
        "metadata.azure.internal",
        "instance-data",
    }
)

_BLOCKED_METADATA_IPS: FrozenSet[str] = frozenset({"100.100.100.200", "fd00:ec2::254"})

_DEFAULT_INGEST_HOST = (urlparse(DEFAULT_ENDPOINT).hostname or "").lower()

_TOKEN_SPLIT_RE = re.compile(r"[.\-_/:]+")
_NON_CANONICAL_INT_RE = re.compile(r"^(?:\d+|0x[0-9a-f]+)$", re.IGNORECASE)
_OCTAL_OR_HEX_LABEL_RE = re.compile(r"^(?:0\d+|0x[0-9a-f]+)$", re.IGNORECASE)

_active_sandbox_target: contextvars.ContextVar[Optional["SandboxTarget"]] = contextvars.ContextVar(
    "agentreplay_sandbox_target", default=None
)

_env_lock = threading.Lock()
_ENV_MISSING = object()


def get_sandbox_target() -> Optional["SandboxTarget"]:
    """Return the active `SandboxTarget` for the currently executing sandboxed tool, if any."""
    return _active_sandbox_target.get()


def _tokenize(text: str) -> List[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split(text.lower()) if tok]


def validate_environment_name(value: Any, *, source: str) -> str:
    """Ensure an environment label is a non-empty, non-production string."""
    if not isinstance(value, str) or not value.strip():
        raise SandboxConfigurationError(f"{source} must be a non-empty environment string.")
    normalized = value.strip().lower()
    tokens = _tokenize(normalized)
    if normalized in PRODUCTION_ENV_VALUES or any(tok in PRODUCTION_ENV_VALUES for tok in tokens):
        raise ProductionEndpointError(
            f"Refusing sandbox execution: {source}='{value}' indicates a production environment."
        )
    return value.strip()


def validate_process_environment() -> None:
    """Fail loudly if the current process environment indicates production."""
    for var in ENV_INDICATOR_VARS:
        # Use direct mapping lookup rather than os.environ.get() so internal
        # safety checks never trigger nondeterminism checkpoint recording.
        if var in os.environ:
            val = os.environ[var]
            if val.strip():
                validate_environment_name(val, source=f"process env {var}")


def _host_matches(hostname: str, patterns: Iterable[str]) -> bool:
    for raw in patterns:
        if not isinstance(raw, str):
            continue
        pattern = raw.strip().lower().rstrip(".")
        if not pattern:
            continue
        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".example.com"
            if hostname.endswith(suffix) or hostname == pattern[2:]:
                return True
        elif hostname == pattern:
            return True
    return False


def _is_non_canonical_ip_host(hostname: str) -> bool:
    if ":" in hostname:
        return False
    if _NON_CANONICAL_INT_RE.match(hostname):
        return True
    labels = hostname.split(".")
    if len(labels) == 4 and all(
        re.match(r"^(?:\d+|0x[0-9a-f]+)$", lbl, re.IGNORECASE) for lbl in labels
    ):
        if any(_OCTAL_OR_HEX_LABEL_RE.match(lbl) for lbl in labels):
            return True
    return False


def sanitize_endpoint_for_recording(endpoint: str) -> str:
    """Strip userinfo, query string, and fragment before persisting endpoint metadata."""
    parsed = urlparse(endpoint)
    netloc = parsed.hostname or ""
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


def validate_sandbox_endpoint(
    endpoint: Any,
    *,
    allowed_hosts: Iterable[str] = (),
    blocked_hosts: Iterable[str] = (),
    allow_external_hosts: bool = False,
) -> str:
    """Loudly reject production, metadata, credential-bearing, or unverified endpoints."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise SandboxConfigurationError("Sandbox target endpoint must be a non-empty URL or DSN string.")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in endpoint):
        raise SandboxConfigurationError(
            f"Invalid sandbox endpoint '{endpoint}': control characters and whitespace are not allowed."
        )

    parsed = urlparse(endpoint)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SandboxConfigurationError(
            f"Unsupported sandbox endpoint scheme '{scheme or '<missing>'}' in '{endpoint}'."
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ProductionEndpointError(
            f"Refusing sandbox endpoint '{sanitize_endpoint_for_recording(endpoint)}': "
            "userinfo or embedded credentials in URLs are not allowed."
        )

    if scheme == "sqlite" and not parsed.netloc:
        path_tokens = _tokenize(parsed.path)
        if any(tok in PRODUCTION_HOST_TOKENS for tok in path_tokens):
            raise ProductionEndpointError(
                f"Refusing sandbox endpoint '{endpoint}': path contains a production indicator."
            )
        return endpoint

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SandboxConfigurationError(
            f"Invalid sandbox endpoint '{endpoint}': missing hostname."
        )

    if _is_non_canonical_ip_host(hostname):
        raise ProductionEndpointError(
            f"Refusing sandbox endpoint '{endpoint}': non-canonical numeric/octal/hex IP host is blocked."
        )

    parsed_ip: Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]] = None
    try:
        raw_ip = ipaddress.ip_address(hostname)
        parsed_ip = getattr(raw_ip, "ipv4_mapped", None) or raw_ip
    except ValueError:
        parsed_ip = None

    if parsed_ip is not None:
        if (
            parsed_ip.is_link_local
            or parsed_ip.is_unspecified
            or parsed_ip.is_multicast
            or str(parsed_ip) in _BLOCKED_METADATA_IPS
        ):
            raise ProductionEndpointError(
                f"Refusing unsafe/metadata IP '{hostname}' in sandbox endpoint '{endpoint}'."
            )

    if hostname in BLOCKED_METADATA_HOSTS or any(
        hostname.endswith(f".{h}") for h in BLOCKED_METADATA_HOSTS
    ):
        raise ProductionEndpointError(
            f"Refusing cloud metadata host '{hostname}' in sandbox endpoint '{endpoint}'."
        )

    if _DEFAULT_INGEST_HOST and (
        hostname == _DEFAULT_INGEST_HOST or hostname.endswith(f".{_DEFAULT_INGEST_HOST}")
    ):
        raise ProductionEndpointError(
            f"Refusing AgentReplay production ingest endpoint '{hostname}' as a sandbox target."
        )

    if _host_matches(hostname, blocked_hosts):
        raise ProductionEndpointError(
            f"Refusing sandbox endpoint '{endpoint}': host '{hostname}' is explicitly blocked."
        )

    host_tokens = _tokenize(hostname)
    path_tokens = _tokenize(parsed.path)
    if any(tok in PRODUCTION_HOST_TOKENS for tok in host_tokens) or any(
        tok in PRODUCTION_HOST_TOKENS for tok in path_tokens
    ):
        raise ProductionEndpointError(
            f"Refusing sandbox endpoint '{endpoint}': URL resembles a production endpoint."
        )

    is_loopback = (
        hostname == "localhost"
        or hostname.endswith(".localhost")
        or (parsed_ip is not None and parsed_ip.is_loopback)
    )
    if is_loopback:
        return endpoint

    if _host_matches(hostname, allowed_hosts):
        return endpoint

    if allow_external_hosts:
        return endpoint

    has_sandbox_indicator = any(tok in SANDBOX_INDICATOR_TOKENS for tok in host_tokens) or any(
        hostname.endswith(tld) for tld in SANDBOX_INDICATOR_TLDS
    )
    if has_sandbox_indicator:
        return endpoint

    raise ProductionEndpointError(
        f"Refusing sandbox endpoint '{endpoint}': host '{hostname}' is neither local nor "
        "marked as a sandbox/staging/test host. Add it to allowed_hosts or set "
        "allow_external_hosts=True only after verifying it is non-production."
    )


def validate_env_mapping(
    env: Dict[str, str],
    *,
    allowed_hosts: Iterable[str] = (),
    blocked_hosts: Iterable[str] = (),
    allow_external_hosts: bool = False,
) -> Dict[str, str]:
    """Validate an env var mapping so production URLs or prod env flags cannot hide inside it."""
    if not isinstance(env, dict):
        raise SandboxConfigurationError("Sandbox env must be a mapping of string keys to string values.")
    validated: Dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not key.strip():
            raise SandboxConfigurationError("Sandbox env keys must be non-empty strings.")
        if not isinstance(value, str):
            raise SandboxConfigurationError(f"Sandbox env['{key}'] must be a string.")
        if key.upper() in ENV_INDICATOR_VARS and value.strip():
            validate_environment_name(value, source=f"sandbox env[{key!r}]")
        if "://" in value:
            validate_sandbox_endpoint(
                value,
                allowed_hosts=allowed_hosts,
                blocked_hosts=blocked_hosts,
                allow_external_hosts=allow_external_hosts,
            )
        validated[key] = value
    return validated


def _coerce_host_tuple(value: Any, *, field_name: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raise SandboxConfigurationError(f"{field_name} must be a sequence of hostnames, not a bare string.")
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise SandboxConfigurationError(f"{field_name} must be a sequence of hostnames.")
    result: List[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise SandboxConfigurationError(f"{field_name} entries must be non-empty strings.")
        result.append(item.strip())
    return tuple(result)


@dataclass(frozen=True)
class SandboxTarget:
    """Declared non-production sandbox target for a single opted-in tool."""

    endpoint: str
    environment: str = "sandbox"
    env: Dict[str, str] = field(default_factory=dict)
    allowed_hosts: Tuple[str, ...] = ()
    blocked_hosts: Tuple[str, ...] = ()
    allow_external_hosts: bool = False
    timeout: Optional[float] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.allow_external_hosts, bool):
            raise SandboxConfigurationError("SandboxTarget.allow_external_hosts must be a boolean.")
        allowed = _coerce_host_tuple(self.allowed_hosts, field_name="allowed_hosts")
        blocked = _coerce_host_tuple(self.blocked_hosts, field_name="blocked_hosts")
        object.__setattr__(self, "allowed_hosts", allowed)
        object.__setattr__(self, "blocked_hosts", blocked)
        object.__setattr__(
            self,
            "environment",
            validate_environment_name(self.environment, source="SandboxTarget.environment"),
        )
        validate_sandbox_endpoint(
            self.endpoint,
            allowed_hosts=allowed,
            blocked_hosts=blocked,
            allow_external_hosts=self.allow_external_hosts,
        )
        validated_env = validate_env_mapping(
            self.env,
            allowed_hosts=allowed,
            blocked_hosts=blocked,
            allow_external_hosts=self.allow_external_hosts,
        )
        object.__setattr__(self, "env", validated_env)
        if not isinstance(self.metadata, dict):
            raise SandboxConfigurationError("SandboxTarget.metadata must be a dict.")
        object.__setattr__(self, "metadata", dict(self.metadata))
        if self.timeout is not None and (
            isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or self.timeout <= 0
        ):
            raise SandboxConfigurationError("SandboxTarget.timeout must be a positive number.")

    @property
    def sanitized_endpoint(self) -> str:
        return sanitize_endpoint_for_recording(self.endpoint)

    @classmethod
    def from_dict(
        cls,
        data: Dict[str, Any],
        *,
        default_environment: str = "sandbox",
        inherited_allowed_hosts: Tuple[str, ...] = (),
        inherited_blocked_hosts: Tuple[str, ...] = (),
        inherited_allow_external_hosts: bool = False,
        inherited_env: Optional[Dict[str, str]] = None,
    ) -> "SandboxTarget":
        if not isinstance(data, dict):
            raise SandboxConfigurationError("Tool sandbox declaration must be an object/dict.")
        endpoint = data.get("endpoint")
        if not endpoint:
            raise SandboxConfigurationError("Tool sandbox declaration is missing 'endpoint'.")
        merged_env = dict(inherited_env or {})
        raw_env = data.get("env") or {}
        if not isinstance(raw_env, dict):
            raise SandboxConfigurationError("Tool sandbox 'env' must be an object/dict.")
        merged_env.update(raw_env)

        target_allowed = _coerce_host_tuple(data.get("allowed_hosts", ()), field_name="allowed_hosts")
        target_blocked = _coerce_host_tuple(data.get("blocked_hosts", ()), field_name="blocked_hosts")
        allow_ext = data.get("allow_external_hosts", inherited_allow_external_hosts)
        if not isinstance(allow_ext, bool):
            raise SandboxConfigurationError("allow_external_hosts must be a boolean.")

        return cls(
            endpoint=endpoint,
            environment=data.get("environment", default_environment),
            env=merged_env,
            allowed_hosts=tuple(dict.fromkeys((*inherited_allowed_hosts, *target_allowed))),
            blocked_hosts=tuple(dict.fromkeys((*inherited_blocked_hosts, *target_blocked))),
            allow_external_hosts=allow_ext,
            timeout=data.get("timeout"),
            metadata=data.get("metadata") or {},
        )


@dataclass(frozen=True)
class SandboxConfig:
    """Explicit configuration declaring allowed sandbox targets for replay."""

    tools: Dict[str, SandboxTarget] = field(default_factory=dict)
    environment: str = "sandbox"
    allowed_hosts: Tuple[str, ...] = ()
    blocked_hosts: Tuple[str, ...] = ()
    allow_external_hosts: bool = False
    env: Dict[str, str] = field(default_factory=dict)
    redact: Optional[RedactFn] = None
    output_path: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.allow_external_hosts, bool):
            raise SandboxConfigurationError("SandboxConfig.allow_external_hosts must be a boolean.")
        allowed = _coerce_host_tuple(self.allowed_hosts, field_name="allowed_hosts")
        blocked = _coerce_host_tuple(self.blocked_hosts, field_name="blocked_hosts")
        object.__setattr__(self, "allowed_hosts", allowed)
        object.__setattr__(self, "blocked_hosts", blocked)
        object.__setattr__(
            self,
            "environment",
            validate_environment_name(self.environment, source="SandboxConfig.environment"),
        )
        validated_env = validate_env_mapping(
            self.env,
            allowed_hosts=allowed,
            blocked_hosts=blocked,
            allow_external_hosts=self.allow_external_hosts,
        )
        object.__setattr__(self, "env", validated_env)

        if not isinstance(self.tools, dict):
            raise SandboxConfigurationError("SandboxConfig.tools must be a dict mapping tool names to targets.")

        normalized_tools: Dict[str, SandboxTarget] = {}
        for tool_name, raw_target in self.tools.items():
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise SandboxConfigurationError("SandboxConfig.tools keys must be non-empty tool names.")
            if isinstance(raw_target, SandboxTarget):
                merged_env = dict(validated_env)
                merged_env.update(raw_target.env)
                target = SandboxTarget(
                    endpoint=raw_target.endpoint,
                    environment=raw_target.environment,
                    env=merged_env,
                    allowed_hosts=tuple(dict.fromkeys((*allowed, *raw_target.allowed_hosts))),
                    blocked_hosts=tuple(dict.fromkeys((*blocked, *raw_target.blocked_hosts))),
                    allow_external_hosts=raw_target.allow_external_hosts or self.allow_external_hosts,
                    timeout=raw_target.timeout,
                    metadata=raw_target.metadata,
                )
            elif isinstance(raw_target, dict):
                target = SandboxTarget.from_dict(
                    raw_target,
                    default_environment=self.environment,
                    inherited_allowed_hosts=allowed,
                    inherited_blocked_hosts=blocked,
                    inherited_allow_external_hosts=self.allow_external_hosts,
                    inherited_env=validated_env,
                )
            elif isinstance(raw_target, str):
                target = SandboxTarget(
                    endpoint=raw_target,
                    environment=self.environment,
                    env=validated_env,
                    allowed_hosts=allowed,
                    blocked_hosts=blocked,
                    allow_external_hosts=self.allow_external_hosts,
                )
            else:
                raise SandboxConfigurationError(
                    f"SandboxConfig.tools['{tool_name}'] must be a SandboxTarget, dict, or endpoint URL."
                )
            normalized_tools[tool_name] = target

        object.__setattr__(self, "tools", normalized_tools)
        if self.output_path is not None and (
            not isinstance(self.output_path, str) or not self.output_path.strip()
        ):
            raise SandboxConfigurationError("SandboxConfig.output_path must be a non-empty path string.")

    def validate_target(self, tool_name: str) -> SandboxTarget:
        """Re-validate process environment and target config right before tool execution."""
        validate_process_environment()
        target = self.tools.get(tool_name)
        if target is None:
            raise SandboxConfigurationError(
                f"Tool '{tool_name}' has no sandbox target declared in SandboxConfig."
            )
        validate_environment_name(target.environment, source=f"SandboxTarget[{tool_name!r}].environment")
        validate_sandbox_endpoint(
            target.endpoint,
            allowed_hosts=target.allowed_hosts,
            blocked_hosts=target.blocked_hosts,
            allow_external_hosts=target.allow_external_hosts,
        )
        validate_env_mapping(
            target.env,
            allowed_hosts=target.allowed_hosts,
            blocked_hosts=target.blocked_hosts,
            allow_external_hosts=target.allow_external_hosts,
        )
        return target

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SandboxConfig":
        if not isinstance(data, dict):
            raise SandboxConfigurationError("Sandbox config JSON root must be an object.")
        if "tools" not in data:
            raise SandboxConfigurationError("Sandbox config is missing required 'tools' mapping.")
        allowed = _coerce_host_tuple(data.get("allowed_hosts", ()), field_name="allowed_hosts")
        blocked = _coerce_host_tuple(data.get("blocked_hosts", ()), field_name="blocked_hosts")
        allow_ext = data.get("allow_external_hosts", False)
        if not isinstance(allow_ext, bool):
            raise SandboxConfigurationError("Sandbox config 'allow_external_hosts' must be a boolean.")
        return cls(
            tools=data["tools"],
            environment=data.get("environment", "sandbox"),
            allowed_hosts=allowed,
            blocked_hosts=blocked,
            allow_external_hosts=allow_ext,
            env=data.get("env") or {},
            output_path=data.get("output_path"),
        )

    @classmethod
    def from_file(cls, path: Union[str, Path]) -> "SandboxConfig":
        file_path = Path(path)
        try:
            raw = file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SandboxConfigurationError(
                f"Could not read sandbox config file '{file_path}': {exc}"
            ) from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SandboxConfigurationError(
                f"Sandbox config file '{file_path}' is not valid JSON: {exc}"
            ) from exc
        return cls.from_dict(data)


@dataclass
class SandboxSpan:
    """One recorded sandboxed tool execution, stored separately from production spans."""

    id: str
    run_id: str
    source_run_id: Optional[str]
    parent_id: Optional[str]
    type: str
    name: str
    sandbox_endpoint: str
    environment: str
    input: dict
    output: Optional[Any]
    error: Optional[dict]
    started_at: datetime
    duration_ms: float
    fingerprint: str

    def to_dict(self) -> dict:
        data = asdict(self)
        data["started_at"] = self.started_at.isoformat()
        return data


class SandboxRecorder:
    """Dedicated in-memory and optional file sink for sandbox tool recordings.

    Completely separate from `SpanCollector` and `BackgroundExporter` so
    sandbox responses never mix with production recordings.
    """

    def __init__(
        self,
        *,
        source_run_id: Optional[str] = None,
        environment: str = "sandbox",
        redact: Optional[RedactFn] = None,
    ) -> None:
        self.sandbox_run_id = str(uuid.uuid4())
        self.source_run_id = source_run_id
        self.environment = environment
        self._redact = redact
        self._lock = threading.Lock()
        self._spans: List[SandboxSpan] = []

    def _effective_redact(self) -> RedactFn:
        if self._redact is not None:
            return self._redact
        if _state.is_initialized():
            cfg_redact = _state.get_config().redact
            if cfg_redact is not None:
                return cfg_redact
        return redact_pii

    def _apply_redaction(self, value: Any) -> Any:
        if value is None:
            return None
        redact_fn = self._effective_redact()
        if isinstance(value, dict):
            return redact_fn(value)
        try:
            return redact_fn(value)
        except (AttributeError, TypeError):
            if isinstance(value, list):
                return [self._apply_redaction(item) for item in value]
            return value

    def record(
        self,
        *,
        span_id: str,
        parent_id: Optional[str],
        name: str,
        target: SandboxTarget,
        input_payload: dict,
        output: Optional[Any],
        error: Optional[dict],
        started_at: datetime,
        duration_ms: float,
    ) -> SandboxSpan:
        fingerprint = compute_fingerprint({"tool": name, "input": input_payload})
        redacted_input = self._apply_redaction(input_payload)
        redacted_output = self._apply_redaction(output)
        redacted_error = self._apply_redaction(error) if isinstance(error, dict) else error

        span = SandboxSpan(
            id=span_id,
            run_id=self.sandbox_run_id,
            source_run_id=self.source_run_id,
            parent_id=parent_id,
            type=SANDBOX_SPAN_TYPE,
            name=name,
            sandbox_endpoint=target.sanitized_endpoint,
            environment=target.environment,
            input=redacted_input,
            output=redacted_output,
            error=redacted_error,
            started_at=started_at,
            duration_ms=duration_ms,
            fingerprint=fingerprint,
        )
        with self._lock:
            self._spans.append(span)
        return span

    @property
    def spans(self) -> List[SandboxSpan]:
        with self._lock:
            return list(self._spans)

    def to_dict(self) -> dict:
        with self._lock:
            serialized = [span.to_dict() for span in self._spans]
        return {
            "kind": SANDBOX_RECORDING_KIND,
            "version": SANDBOX_RECORDING_VERSION,
            "sandbox_run_id": self.sandbox_run_id,
            "source_run_id": self.source_run_id,
            "environment": self.environment,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "spans": serialized,
        }

    def write_to_file(
        self,
        path: Union[str, Path],
        *,
        forbidden_paths: Iterable[Union[str, Path]] = (),
    ) -> Path:
        dest = Path(path)
        resolved_dest = dest.resolve()
        for forbidden in forbidden_paths:
            if forbidden and Path(forbidden).resolve() == resolved_dest:
                raise SandboxConfigurationError(
                    f"Refusing to write sandbox output to '{dest}': cannot overwrite source trace file."
                )

        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, default=str) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".sandbox_", suffix=".tmp", dir=str(dest.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, dest)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return dest


class SandboxSession:
    """Active sandbox replay controller attached to a `ReplaySession`."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        selected_tools: Optional[Iterable[str]] = None,
        source_run_id: Optional[str] = None,
    ) -> None:
        if not isinstance(config, SandboxConfig):
            raise SandboxConfigurationError("sandbox must be a SandboxConfig instance.")
        self.config = config
        self.selected_tools: Optional[FrozenSet[str]] = (
            frozenset(selected_tools) if selected_tools is not None else None
        )
        self.recorder = SandboxRecorder(
            source_run_id=source_run_id,
            environment=config.environment,
            redact=config.redact,
        )
        self.validate_startup()

    def validate_startup(self) -> None:
        validate_process_environment()
        if self.selected_tools is not None:
            for tool_name in sorted(self.selected_tools):
                if not isinstance(tool_name, str) or not tool_name.strip():
                    raise SandboxConfigurationError("sandbox_tools entries must be non-empty strings.")
                if tool_name not in self.config.tools:
                    raise SandboxConfigurationError(
                        f"Tool '{tool_name}' was selected for sandbox replay, but no sandbox "
                        "target is declared for it in SandboxConfig."
                    )
        for tool_name in list(self.config.tools):
            self.config.validate_target(tool_name)

    def should_run_in_sandbox(self, tool_name: str, *, tool_opted_in: bool) -> bool:
        """Enforce two-key opt-in: both tool decorator and sandbox config must agree."""
        if not isinstance(tool_opted_in, bool):
            raise SandboxConfigurationError("Tool sandbox opt-in flag must be a boolean.")

        if self.selected_tools is not None:
            if tool_name in self.selected_tools:
                if not tool_opted_in:
                    raise SandboxConfigurationError(
                        f"Tool '{tool_name}' was selected for sandbox replay, but did not "
                        "explicitly opt in via @agentreplay.tool(sandbox=True)."
                    )
                if tool_name not in self.config.tools:
                    raise SandboxConfigurationError(
                        f"Tool '{tool_name}' is opted in for sandbox replay, but has no "
                        "sandbox target declared in SandboxConfig."
                    )
                return True
            return False

        if tool_name in self.config.tools and not tool_opted_in:
            raise SandboxConfigurationError(
                f"Tool '{tool_name}' is declared in SandboxConfig, but did not explicitly "
                "opt in via @agentreplay.tool(sandbox=True)."
            )
        if tool_opted_in and tool_name not in self.config.tools:
            raise SandboxConfigurationError(
                f"Tool '{tool_name}' opted in via @agentreplay.tool(sandbox=True), but has no "
                "sandbox target declared in SandboxConfig."
            )
        return tool_opted_in and tool_name in self.config.tools

    def prepare_call(self, tool_name: str) -> SandboxTarget:
        return self.config.validate_target(tool_name)


@contextmanager
def scoped_sandbox_env(target: SandboxTarget) -> Iterator[None]:
    """Scope `get_sandbox_target()` and `target.env` strictly around one sandbox tool call."""
    token = _active_sandbox_target.set(target)
    if not target.env:
        try:
            yield
        finally:
            _active_sandbox_target.reset(token)
        return

    previous: Dict[str, Any] = {}
    with _env_lock:
        for key, value in target.env.items():
            previous[key] = os.environ[key] if key in os.environ else _ENV_MISSING
            os.environ[key] = value
    try:
        yield
    finally:
        with _env_lock:
            for key, old_val in previous.items():
                if old_val is _ENV_MISSING:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val
        _active_sandbox_target.reset(token)
