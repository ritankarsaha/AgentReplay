"""Replay-mode LLM client (CLAUDE.md §3.2 Mode A / §4 chunk 3.1).

Monkey-patches the same call sites as `agentreplay/patching/` (Anthropic +
OpenAI chat/responses, sync + async), but instead of making a live API call
and recording a span, it serves the matching recorded response straight
from a `RecordedRun` — no network, no API key, fully deterministic by
construction.

Deliberately a *separate* patch-state machine from `agentreplay/patching/`
(not a mode flag on it): replay and recording are mutually exclusive for a
given call site at a given moment, and keeping them independent means
`agentreplay.init()` (recording) and `replay_mode()` (replay) can't silently
corrupt each other's `_patched` bookkeeping.
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from .. import _state
from ..fingerprint import compute_fingerprint
from ..patching.common import build_call_payload, build_request_payload
from ..sandbox import SandboxConfig, SandboxSession, SandboxSpan
from .exceptions import ReplayDivergence, ReplayedError, ReplayError, SandboxConfigurationError
from .init_guard import suppress_live_init
from .reconstruct import reconstruct_response
from .store import RecordedRun


@dataclass
class ReplaySession:
    """Both halves of an active replay (chunk 3.1 LLM + chunk 3.2 tool).

    `llm` matches/serves `type="llm"` spans (patched into the Anthropic/
    OpenAI SDK classes, see `patch_for_replay()` below). `tool` matches
    `type="tool"` spans and is consulted directly by `agentreplay/tool.py`
    via `_state.get_active_tool_replay_run()` — tool wrapping is our own
    decorator, not a third-party class to monkey-patch, so there's nothing
    to patch for it; it just reads this session's `.tool` run at call time.
    """

    llm: RecordedRun
    tool: RecordedRun
    policy: Optional[RecordedRun] = None
    sandbox: Optional[SandboxSession] = None

    def remaining_count(self) -> int:
        return self.llm.remaining_count() + self.tool.remaining_count()

    @property
    def sandbox_spans(self) -> List[SandboxSpan]:
        return self.sandbox.recorder.spans if self.sandbox is not None else []

# (module path, class name, method name, call-site name, is_async)
_REPLAY_TARGETS: Tuple[Tuple[str, str, str, str, bool], ...] = (
    ("anthropic.resources.messages", "Messages", "create", "anthropic.messages.create", False),
    ("anthropic.resources.messages", "AsyncMessages", "create", "anthropic.messages.create", True),
    (
        "openai.resources.chat.completions",
        "Completions",
        "create",
        "openai.chat.completions.create",
        False,
    ),
    (
        "openai.resources.chat.completions",
        "AsyncCompletions",
        "create",
        "openai.chat.completions.create",
        True,
    ),
    (
        "openai.resources.responses.responses",
        "Responses",
        "create",
        "openai.responses.create",
        False,
    ),
    (
        "openai.resources.responses.responses",
        "AsyncResponses",
        "create",
        "openai.responses.create",
        True,
    ),
)

# (module path, function name, call-site name, is_async) -- module-level functions, not class methods
_MODULE_REPLAY_TARGETS: Tuple[Tuple[str, str, str, bool], ...] = (
    ("litellm", "completion", "litellm.completion", False),
    ("litellm", "acompletion", "litellm.completion", True),
)

# Provider streaming entry points are recorded as v1 placeholders (issue #30),
# so replay refuses them just like `stream=True` calls.
_STREAMING_CALL_SITES = {
    "google.genai.models.generate_content_stream",
    "mistralai.chat.stream",
    "cohere.chat_stream",
    "bedrock.invoke_model_with_response_stream",
    "bedrock.converse_stream",
}

_saved: Dict[str, Tuple[type, str, Any]] = {}
_active = False


def is_active() -> bool:
    return _active


def _resolve_or_raise(
    run: RecordedRun,
    call_site: str,
    kwargs: Optional[dict] = None,
    *,
    args: tuple = (),
    positional_names: tuple = (),
    streaming: bool = False,
    request_payload: Optional[dict] = None,
) -> Any:
    kwargs = kwargs or {}
    if kwargs.get("stream") or streaming or call_site in _STREAMING_CALL_SITES:
        raise ReplayError(
            f"cannot replay a streaming call at '{call_site}': agentreplay only "
            "records an assembled-output placeholder for streaming requests in "
            "v1 (CLAUDE.md §3.4); full chunk capture/replay is a Weeks 2-4 item."
        )

    if request_payload is None:
        if args or positional_names:
            request_payload = build_call_payload(args, kwargs, positional_names)
        else:
            request_payload = build_request_payload(kwargs)
    call = run.resolve(call_site, request_payload)
    if call is None:
        raise ReplayDivergence(
            call_site=call_site,
            request_payload=request_payload,
            fingerprint=compute_fingerprint(request_payload),
            recorded_count=run.call_site_total(call_site),
            expected_request=(
                run.next_request(call_site) if run.strict else run.last_request(call_site)
            ),
        )
    if call.error is not None:
        raise ReplayedError(call.error)
    return reconstruct_response(call_site, call.output)


def _wrap_sync(call_site: str, run: RecordedRun, target: Any = None) -> Any:
    def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        if target is None:
            return _resolve_or_raise(run, call_site, kwargs)
        payload = target.build_request(args, kwargs)
        return _resolve_or_raise(
            run,
            call_site,
            kwargs,
            streaming=target.streaming,
            request_payload=payload,
        )

    return patched


def _wrap_async(call_site: str, run: RecordedRun, target: Any = None) -> Any:
    async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        if target is None:
            return _resolve_or_raise(run, call_site, kwargs)
        payload = target.build_request(args, kwargs)
        return _resolve_or_raise(
            run,
            call_site,
            kwargs,
            streaming=target.streaming,
            request_payload=payload,
        )

    return patched


def _unbound(method_style: Any) -> Any:
    """Adapt a `patched(self, *a, **k)` replay wrapper to a plain module-level function.

    For an async wrapper the call returns the coroutine, which the caller awaits as usual.
    """

    def func(*args: Any, **kwargs: Any) -> Any:
        return method_style(None, *args, **kwargs)

    return func


def _patch_provider_targets_for_replay(run: RecordedRun) -> None:
    from ..patching import cohere_patch, google_genai_patch, mistral_patch
    from ..patching.providers import resolve_target_classes

    for provider_module in (google_genai_patch, mistral_patch, cohere_patch):
        for target in provider_module.REPLAY_TARGETS:
            for cls, original in resolve_target_classes(target):
                key = f"{cls.__module__}.{cls.__qualname__}.{target.method_name}"
                if key in _saved:
                    continue
                _saved[key] = (cls, target.method_name, original)
                wrapper = (
                    _wrap_async(target.call_site, run, target)
                    if target.is_async
                    else _wrap_sync(target.call_site, run, target)
                )
                setattr(cls, target.method_name, wrapper)


def _bedrock_replay_sync(run: RecordedRun, bedrock_patch: Any, original: Any) -> Any:
    def patched(self: Any, operation_name: Any, api_params: Any, *args: Any, **kwargs: Any) -> Any:
        resolved = bedrock_patch.resolve_operation(self, operation_name)
        if resolved is None:
            return original(self, operation_name, api_params, *args, **kwargs)
        call_site, streaming = resolved
        payload = bedrock_patch.normalize_request(api_params)
        return _resolve_or_raise(run, call_site, streaming=streaming, request_payload=payload)

    return patched


def _bedrock_replay_async(run: RecordedRun, bedrock_patch: Any, original: Any) -> Any:
    async def patched(self: Any, operation_name: Any, api_params: Any, *args: Any, **kwargs: Any) -> Any:
        resolved = bedrock_patch.resolve_operation(self, operation_name)
        if resolved is None:
            return await original(self, operation_name, api_params, *args, **kwargs)
        call_site, streaming = resolved
        payload = bedrock_patch.normalize_request(api_params)
        return _resolve_or_raise(run, call_site, streaming=streaming, request_payload=payload)

    return patched


def _wrap_bedrock_client_for_replay(client: Any, run: RecordedRun, bedrock_patch: Any) -> None:
    for method_name, (call_site, streaming) in bedrock_patch.METHOD_OPERATIONS.items():
        original = getattr(client, method_name, None)
        if original is None or not callable(original):
            continue

        def patched(
            *args: Any,
            _orig: Any = original,
            _call_site: str = call_site,
            _streaming: bool = streaming,
            **kwargs: Any,
        ) -> Any:
            payload = bedrock_patch.normalize_method_request(args, kwargs)
            return _resolve_or_raise(
                run, _call_site, streaming=_streaming, request_payload=payload
            )

        key = f"{id(client)}.{method_name}"
        if key in _saved:
            continue
        _saved[key] = (client, method_name, original)
        try:
            setattr(client, method_name, patched)
        except Exception:
            _saved.pop(key, None)


def _patch_bedrock_dispatch_for_replay(run: RecordedRun) -> None:
    from ..patching import bedrock_patch

    patched_any = False
    for module_path, class_name, is_async in bedrock_patch.REPLAY_DISPATCH_TARGETS:
        try:
            module = importlib.import_module(module_path)
        except ImportError:
            continue
        cls = getattr(module, class_name, None)
        original = getattr(cls, "_make_api_call", None) if cls is not None else None
        if original is None or not callable(original):
            continue
        key = f"{module_path}.{class_name}._make_api_call"
        if key in _saved:
            continue
        _saved[key] = (cls, "_make_api_call", original)
        wrapper = (
            _bedrock_replay_async(run, bedrock_patch, original)
            if is_async
            else _bedrock_replay_sync(run, bedrock_patch, original)
        )
        setattr(cls, "_make_api_call", wrapper)
        patched_any = True

    if patched_any:
        return
    # Fallback matching the recording patch for fake/older boto3-style clients.
    try:
        boto3 = importlib.import_module("boto3")
    except ImportError:
        return
    original_client = getattr(boto3, "client", None)
    if original_client is None or not callable(original_client):
        return
    key = "boto3.client"
    if key in _saved:
        return
    _saved[key] = (boto3, "client", original_client)

    def patched_client(*args: Any, **kwargs: Any) -> Any:
        client = original_client(*args, **kwargs)
        _wrap_bedrock_client_for_replay(client, run, bedrock_patch)
        return client

    boto3.client = patched_client


def patch_for_replay(run: RecordedRun) -> None:
    """Monkey-patch every available LLM call site into replay mode for `run`.

    Skips any provider whose package isn't installed, same as the recording
    patches. If replay mode is already active, unpatches first (single
    active `RecordedRun` at a time, mirrors the recording patches' model).
    """
    global _active
    if _active:
        unpatch_replay()

    for module_path, class_name, method_name, call_site, is_async in _REPLAY_TARGETS:
        try:
            module = importlib.import_module(module_path)
        except ImportError:
            continue
        cls = getattr(module, class_name, None)
        if cls is None:
            continue

        key = f"{module_path}.{class_name}.{method_name}"
        _saved[key] = (cls, method_name, getattr(cls, method_name))
        wrapper = _wrap_async(call_site, run) if is_async else _wrap_sync(call_site, run)
        setattr(cls, method_name, wrapper)

    for module_path, func_name, call_site, is_async in _MODULE_REPLAY_TARGETS:
        try:
            module = importlib.import_module(module_path)
        except ImportError:
            continue
        if not hasattr(module, func_name):
            continue
        key = f"{module_path}.{func_name}"
        _saved[key] = (module, func_name, getattr(module, func_name))
        inner = _wrap_async(call_site, run) if is_async else _wrap_sync(call_site, run)
        setattr(module, func_name, _unbound(inner))

    _patch_provider_targets_for_replay(run)
    _patch_bedrock_dispatch_for_replay(run)
    _active = True


def unpatch_replay() -> None:
    """Restore every method `patch_for_replay()` touched."""
    global _active
    for cls, method_name, original in _saved.values():
        setattr(cls, method_name, original)
    _saved.clear()
    _active = False


@contextmanager
def replay_mode(
    spans: Any,
    strict_matching: bool = False,
    *,
    sandbox: Optional[SandboxConfig] = None,
    sandbox_tools: Optional[Iterable[str]] = None,
    sandbox_output: Optional[Union[str, Path]] = None,
    source_run_id: Optional[str] = None,
    forbidden_output_paths: Iterable[Union[str, Path]] = (),
) -> Iterator[ReplaySession]:
    """Patch all LLM call sites and arm tool replay for the `with` block.

    `spans` is a recorded trace's spans — a list of `Span`, `Span.to_dict()`
    dicts, or ingest-API span dicts (e.g. the `spans` field of
    `GET /v1/runs/{run_id}`). Builds two `RecordedRun`s from the same list
    (one per `type="llm"`, one per `type="tool"`) and activates both:
    Anthropic/OpenAI SDK classes are monkey-patched to serve recorded LLM
    responses (chunk 3.1); any `@agentreplay.tool`-decorated function called
    inside the block is served its recorded output WITHOUT running the real
    function body by default (chunk 3.2 — tools are always mocked in replay,
    CLAUDE.md §9 risk #3, never a live side effect).

    To run selected opted-in tools (`@agentreplay.tool(sandbox=True)`)
    against a declared non-production sandbox, pass `sandbox=SandboxConfig(...)`.
    Sandbox tool responses are recorded separately on `session.sandbox_spans`
    (and optionally written to `sandbox_output`), never mixed into production
    recordings.

    Yields a `ReplaySession` (inspect `.remaining_count()` after the block
    to see if any recorded calls went unused). Raises `ReplayDivergence` if
    a live call/tool invocation has no recorded match, or `ReplayedError`
    if the matched recorded call originally failed. Always unpatches /
    disarms on exit, even on exception.

    `strict_matching=True` makes LLM replay fingerprint-only: a request that
    differs from every unconsumed recording raises `ReplayDivergence` (with a
    diff) instead of receiving the next recorded response. Default is False.
    """
    sandbox_session: Optional[SandboxSession] = None
    effective_output: Optional[Union[str, Path]] = None
    forbidden_list = tuple(forbidden_output_paths)

    if sandbox is None:
        if sandbox_tools is not None:
            raise SandboxConfigurationError(
                "sandbox_tools was specified without a SandboxConfig. Declare a sandbox in config first."
            )
        if sandbox_output is not None:
            raise SandboxConfigurationError(
                "sandbox_output was specified without a SandboxConfig. Declare a sandbox in config first."
            )
    else:
        sandbox_session = SandboxSession(
            sandbox,
            selected_tools=sandbox_tools,
            source_run_id=source_run_id,
        )
        effective_output = sandbox_output if sandbox_output is not None else sandbox.output_path
        if effective_output is not None:
            resolved_dest = Path(effective_output).resolve()
            for forbidden in forbidden_list:
                if forbidden and Path(forbidden).resolve() == resolved_dest:
                    raise SandboxConfigurationError(
                        f"Refusing to write sandbox output to '{effective_output}': "
                        "cannot overwrite source trace file."
                    )

    session = ReplaySession(
        llm=RecordedRun(spans, span_type="llm", strict=strict_matching),
        tool=RecordedRun(spans, span_type="tool"),
        policy=RecordedRun(spans, span_type="policy"),
        sandbox=sandbox_session,
    )
    patch_for_replay(session.llm)
    _state.set_active_tool_replay_run(session.tool)
    _state.set_active_policy_replay_run(session.policy)
    _state.set_active_sandbox_session(sandbox_session)
    try:
        yield session
    finally:
        unpatch_replay()
        _state.set_active_tool_replay_run(None)
        _state.set_active_policy_replay_run(None)
        _state.set_active_sandbox_session(None)
        if sandbox_session is not None and effective_output is not None:
            sandbox_session.recorder.write_to_file(
                effective_output, forbidden_paths=forbidden_list
            )


@contextmanager
def mock_tools_mode(spans: Any) -> Iterator[RecordedRun]:
    """Mode B: tools served from the recording, LLM calls stay live.

    The entrypoint's own `agentreplay.init()` is forced to `enabled=False` for the
    duration (same as strict replay): a regression test must not need credentials, and
    must never re-record itself as a new production run.
    """
    run = RecordedRun(spans, span_type="tool")
    _state.set_active_tool_replay_run(run)
    try:
        with suppress_live_init():
            yield run
    finally:
        _state.set_active_tool_replay_run(None)