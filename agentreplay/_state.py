from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from .config import Config
from .exceptions import ConfigurationError
from .exporter import BackgroundExporter

_lock = threading.Lock()
_config: Optional[Config] = None
_run_id: Optional[str] = None
_exporter: Optional[BackgroundExporter] = None

# The active `RecordedRun` for tool replay (chunk 3.2), set by
# `agentreplay.replay.client.replay_mode()`. Typed `Any` (not the concrete
# `RecordedRun` class) so core never imports the optional `agentreplay.replay`
# subpackage — `agentreplay/tool.py` only calls `.resolve()`/`.call_site_total()`
# on whatever's here, duck-typed. `None` means "no replay session active,
# behave normally" (the default, and what `reset()` restores).
_active_tool_replay_run: Optional[Any] = None

# Recorded `policy` spans served back during strict replay (see `tool.py`).
_active_policy_replay_run: Optional[Any] = None

# Active `SandboxSession` for opted-in tool sandbox replay (Issue #157).
_active_sandbox_session: Optional[Any] = None

# Optional enforcement hook consulted by `@agentreplay.tool` before the body runs.
_tool_guard: Optional[Any] = None

# Thread-local stack of "current node span id" (chunk 2.1). Framework
# adapters (e.g. the LangGraph callback handler) push the active node's span
# id while a node is executing, so that LLM/tool spans recorded via Layer 1
# patching (1.2/1.3) and Layer 3 tool wrapping nest under that node.
_node_stack_local = threading.local()
_sandbox_stack_local = threading.local()

# Per-name sequence counters for nondeterminism capture (e.g.
# "time.time" -> 0, 1, 2, ...), used to fingerprint recorded
# checkpoint spans for replay matching (call-site + sequence).
_nondeterminism_lock = threading.Lock()
_nondeterminism_seq: Dict[str, int] = {}


def set_config(config: Config) -> None:
    global _config
    with _lock:
        _config = config


def get_config() -> Config:
    if _config is None:
        raise ConfigurationError(
            "agentreplay is not initialized. Call agentreplay.init() first."
        )
    return _config


def is_initialized() -> bool:
    return _config is not None


def set_run_id(run_id: str) -> None:
    global _run_id
    with _lock:
        _run_id = run_id


def get_run_id() -> str:
    if _run_id is None:
        raise ConfigurationError(
            "agentreplay is not initialized. Call agentreplay.init() first."
        )
    if _config is not None and _config.run_window == "hour":
        # A long-lived process gets a fresh, stable run id every UTC hour, so each
        # hour is its own run: uuid5 of (process run id, hour) -> no state to rotate.
        hour = int(time.time() // 3600)
        return str(uuid.uuid5(uuid.UUID(_run_id), f"hour:{hour}"))
    return _run_id


def set_exporter(exporter: Optional[BackgroundExporter]) -> None:
    global _exporter
    with _lock:
        _exporter = exporter


def get_exporter() -> Optional[BackgroundExporter]:
    return _exporter


# While > 0 (replay / regression-test runs), `agentreplay.init()` is forced to enabled=False,
# even when the caller imported `init` by reference (`from agentreplay import init`).
_init_suppress_depth = 0


def suppress_init(delta: int) -> None:
    global _init_suppress_depth
    with _lock:
        _init_suppress_depth = max(0, _init_suppress_depth + delta)


def init_suppressed() -> bool:
    return _init_suppress_depth > 0


def set_active_tool_replay_run(run: Optional[Any]) -> None:
    global _active_tool_replay_run
    with _lock:
        _active_tool_replay_run = run


def get_active_tool_replay_run() -> Optional[Any]:
    return _active_tool_replay_run


def set_active_policy_replay_run(run: Optional[Any]) -> None:
    global _active_policy_replay_run
    with _lock:
        _active_policy_replay_run = run


def get_active_policy_replay_run() -> Optional[Any]:
    return _active_policy_replay_run


def set_tool_guard(guard: Optional[Any]) -> None:
    global _tool_guard
    with _lock:
        _tool_guard = guard


def get_tool_guard() -> Optional[Any]:
    return _tool_guard


def set_active_sandbox_session(session: Optional[Any]) -> None:
    global _active_sandbox_session
    with _lock:
        _active_sandbox_session = session


def get_active_sandbox_session() -> Optional[Any]:
    return _active_sandbox_session


def _node_stack() -> List[str]:
    stack = getattr(_node_stack_local, "stack", None)
    if stack is None:
        stack = []
        _node_stack_local.stack = stack
    return stack


def push_parent_span_id(span_id: str) -> None:
    """Mark `span_id` (a node span) as the current parent for this thread."""
    _node_stack().append(span_id)


def pop_parent_span_id(span_id: str) -> None:
    """Unmark `span_id` as an active parent.

    Removes by value (not strict LIFO pop): node enter/exit is normally
    well-nested per thread, but async/concurrent node execution can finish
    out of order, so a plain `pop()` could evict the wrong entry.
    """
    stack = _node_stack()
    try:
        stack.remove(span_id)
    except ValueError:
        pass


def peek_parent_span_id() -> Optional[str]:
    """Return the innermost active node span id for this thread, if any."""
    stack = _node_stack()
    return stack[-1] if stack else None


def _sandbox_stack() -> List[str]:
    stack = getattr(_sandbox_stack_local, "stack", None)
    if stack is None:
        stack = []
        _sandbox_stack_local.stack = stack
    return stack


def push_sandbox_span_id(span_id: str) -> None:
    _sandbox_stack().append(span_id)


def pop_sandbox_span_id(span_id: str) -> None:
    stack = _sandbox_stack()
    try:
        stack.remove(span_id)
    except ValueError:
        pass


def peek_sandbox_parent_span_id() -> Optional[str]:
    stack = _sandbox_stack()
    if stack:
        return stack[-1]
    return peek_parent_span_id()


def next_nondeterminism_seq(name: str) -> int:
    """Return the next 0-based sequence number for a nondeterminism call site `name`."""
    with _nondeterminism_lock:
        seq = _nondeterminism_seq.get(name, 0)
        _nondeterminism_seq[name] = seq + 1
        return seq


def reset() -> None:
    """Clear global state. Intended for tests."""
    global _config, _run_id, _exporter, _active_tool_replay_run
    global _active_policy_replay_run, _tool_guard, _init_suppress_depth
    global _active_sandbox_session
    with _lock:
        _init_suppress_depth = 0
        if _exporter is not None:
            _exporter.shutdown()
        _config = None
        _run_id = None
        _exporter = None
        _active_tool_replay_run = None
        _active_policy_replay_run = None
        _active_sandbox_session = None
        _tool_guard = None
    _node_stack().clear()
    _sandbox_stack().clear()
    with _nondeterminism_lock:
        _nondeterminism_seq.clear()
