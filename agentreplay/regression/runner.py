"""N-trial regression runner: Mode B (live LLM calls, mocked tools).

Runs the same shape the generated pytest file uses — `mock_tools_mode()` +
`call_entrypoint_with_input()` + `assertions.run_assertion_spec()` — looped
`trials` times in-process and aggregated into a pass rate.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx

from ..replay.client import _MODULE_REPLAY_TARGETS, _REPLAY_TARGETS, mock_tools_mode
from ..replay.exceptions import TraceFetchError
from ..replay.runner import resolve_entrypoint
from ..testgen.assertions import SemanticJudgeNotConfigured, run_assertion_spec
from ..testgen.entrypoint import call_entrypoint_with_input

_INFRA_EXCEPTION_NAMES = frozenset(
    {
        "APIConnectionError",
        "APIError",
        "APIStatusError",
        "APITimeoutError",
        "AuthenticationError",
        "BrokenPipeError",
        "ConnectError",
        "ConnectionAbortedError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "HTTPStatusError",
        "InternalServerError",
        "ModelTimeoutError",
        "PermissionDeniedError",
        "ProviderUnavailableError",
        "RateLimitError",
        "ReadTimeout",
        "RequestError",
        "SemanticJudgeNotConfigured",
        "ServiceUnavailableError",
        "TimeoutError",
        "TimeoutException",
        "TraceFetchError",
        "WriteTimeout",
    }
)

_DEFAULT_PRICES_PER_M_USD: Dict[str, Tuple[float, float]] = {
    "muse-spark": (1.25, 4.25),
}


@dataclass
class RegressionCase:
    case_id: str
    title: str
    entrypoint: str
    recorded_input: Any
    tool_spans: List[dict] = field(default_factory=list)
    assertion_spec: Optional[dict] = None
    priority: str = "P1"


@dataclass
class TrialResult:
    trial: int
    passed: bool
    error: Optional[str] = None
    duration_ms: float = 0.0
    model: Optional[str] = None
    error_kind: Optional[str] = None
    cost_usd: Optional[float] = None
    llm_calls: int = 0


@dataclass
class CaseRunResult:
    case_id: str
    title: str
    priority: str
    trials: int
    passes: int
    trial_results: List[TrialResult] = field(default_factory=list)
    model: Optional[str] = None
    infra_errors: int = 0
    cached: bool = False
    skipped_reason: Optional[str] = None
    cost_usd: float = 0.0
    llm_calls: int = 0

    @property
    def pass_rate(self) -> float:
        return self.passes / self.trials if self.trials else 0.0

    @property
    def valid_trials(self) -> int:
        return max(0, self.trials - self.infra_errors)

    @property
    def valid_pass_rate(self) -> float:
        return self.passes / self.valid_trials if self.valid_trials else 0.0


@dataclass
class _CallTracker:
    calls: int = 0
    cost_usd: float = 0.0


def classify_error_kind(exc: BaseException) -> str:
    if getattr(exc, "error_kind", None) == "infrastructure" or getattr(
        exc, "is_infrastructure_error", False
    ):
        return "infrastructure"
    if isinstance(
        exc,
        (
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
            ImportError,
            ModuleNotFoundError,
            httpx.HTTPError,
            SemanticJudgeNotConfigured,
            TraceFetchError,
        ),
    ):
        return "infrastructure"
    if any(cls.__name__ in _INFRA_EXCEPTION_NAMES for cls in type(exc).__mro__):
        return "infrastructure"
    return "agent"


def _extract_usage_tokens(response: Any) -> Tuple[int, int]:
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if usage is None:
        return 0, 0
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        completion = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        return int(prompt), int(completion)
    prompt = getattr(usage, "prompt_tokens", None) or getattr(usage, "input_tokens", None) or 0
    completion = (
        getattr(usage, "completion_tokens", None) or getattr(usage, "output_tokens", None) or 0
    )
    return int(prompt), int(completion)


def _record_call_cost(
    tracker: _CallTracker,
    model: str,
    response: Any,
    pricing: Dict[str, Tuple[float, float]],
) -> None:
    tracker.calls += 1
    prices = next((p for prefix, p in pricing.items() if model.startswith(prefix)), None)
    if prices is None:
        return
    prompt_tokens, completion_tokens = _extract_usage_tokens(response)
    tracker.cost_usd += (prompt_tokens * prices[0] + completion_tokens * prices[1]) / 1e6


@contextmanager
def model_override_mode(
    model: Optional[str],
    *,
    pricing: Optional[Dict[str, Tuple[float, float]]] = None,
) -> Iterator[_CallTracker]:
    tracker = _CallTracker()
    if model is None:
        yield tracker
        return

    active_pricing = pricing or _DEFAULT_PRICES_PER_M_USD
    prev_env = os.environ.get("AGENTREPLAY_MODEL")
    os.environ["AGENTREPLAY_MODEL"] = model
    saved: Dict[str, Tuple[Any, str, Any]] = {}
    depth = [0]

    def _call_with_override(call: Any) -> Tuple[Any, bool]:
        is_outer = depth[0] == 0
        depth[0] += 1
        try:
            response = call(is_outer)
        finally:
            depth[0] -= 1
        if is_outer:
            _record_call_cost(tracker, model, response, active_pricing)
        return response, is_outer

    def _wrap_sync_method(original: Any) -> Any:
        def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            def _invoke(is_outer: bool) -> Any:
                call_kwargs = dict(kwargs)
                if is_outer:
                    call_kwargs["model"] = model
                return original(self, *args, **call_kwargs)

            response, _ = _call_with_override(_invoke)
            return response

        return wrapped

    def _wrap_async_method(original: Any) -> Any:
        async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            is_outer = depth[0] == 0
            depth[0] += 1
            try:
                call_kwargs = dict(kwargs)
                if is_outer:
                    call_kwargs["model"] = model
                response = await original(self, *args, **call_kwargs)
            finally:
                depth[0] -= 1
            if is_outer:
                _record_call_cost(tracker, model, response, active_pricing)
            return response

        return wrapped

    def _wrap_sync_func(original: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            def _invoke(is_outer: bool) -> Any:
                call_kwargs = dict(kwargs)
                if is_outer:
                    call_kwargs["model"] = model
                return original(*args, **call_kwargs)

            response, _ = _call_with_override(_invoke)
            return response

        return wrapped

    def _wrap_async_func(original: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            is_outer = depth[0] == 0
            depth[0] += 1
            try:
                call_kwargs = dict(kwargs)
                if is_outer:
                    call_kwargs["model"] = model
                response = await original(*args, **call_kwargs)
            finally:
                depth[0] -= 1
            if is_outer:
                _record_call_cost(tracker, model, response, active_pricing)
            return response

        return wrapped

    try:
        for module_path, class_name, method_name, _call_site, is_async in _REPLAY_TARGETS:
            try:
                module = importlib.import_module(module_path)
            except ImportError:
                continue
            cls = getattr(module, class_name, None)
            if cls is None or not hasattr(cls, method_name):
                continue
            key = f"{module_path}.{class_name}.{method_name}"
            original = getattr(cls, method_name)
            saved[key] = (cls, method_name, original)
            setattr(
                cls,
                method_name,
                _wrap_async_method(original) if is_async else _wrap_sync_method(original),
            )

        for module_path, func_name, _call_site, is_async in _MODULE_REPLAY_TARGETS:
            try:
                module = importlib.import_module(module_path)
            except ImportError:
                continue
            if not hasattr(module, func_name):
                continue
            key = f"{module_path}.{func_name}"
            original = getattr(module, func_name)
            saved[key] = (module, func_name, original)
            setattr(
                module,
                func_name,
                _wrap_async_func(original) if is_async else _wrap_sync_func(original),
            )

        yield tracker
    finally:
        for target, attr, original in saved.values():
            setattr(target, attr, original)
        if prev_env is None:
            os.environ.pop("AGENTREPLAY_MODEL", None)
        else:
            os.environ["AGENTREPLAY_MODEL"] = prev_env


def _invoke_with_timeout(
    func: Any, recorded_input: Any, timeout_s: Optional[float]
) -> Any:
    if timeout_s is None:
        return call_entrypoint_with_input(func, recorded_input)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(call_entrypoint_with_input, func, recorded_input)
        try:
            return future.result(timeout=timeout_s)
        except FuturesTimeoutError as exc:
            raise TimeoutError(f"trial timed out after {timeout_s}s") from exc


def run_trial(
    case: RegressionCase,
    trial_index: int,
    *,
    model: Optional[str] = None,
    timeout_s: Optional[float] = None,
    pricing: Optional[Dict[str, Tuple[float, float]]] = None,
) -> TrialResult:
    """Run `case` once. Only a `resolve_entrypoint()` setup error propagates —
    an assertion failure or agent exception is captured into the result.
    """
    func = resolve_entrypoint(case.entrypoint)
    started = time.monotonic()

    exception: Optional[BaseException] = None
    result: Any = None
    error_kind: Optional[str] = None
    with mock_tools_mode(case.tool_spans) as tool_run:
        with model_override_mode(model, pricing=pricing) as tracker:
            try:
                result = _invoke_with_timeout(func, case.recorded_input, timeout_s)
            except Exception as exc:
                exception = exc

            if exception is not None and classify_error_kind(exception) == "infrastructure":
                passed = False
                error = f"{type(exception).__name__}: {exception}"
                error_kind = "infrastructure"
            else:
                try:
                    run_assertion_spec(
                        case.assertion_spec,
                        tool_run=tool_run,
                        result=result,
                        exception=exception,
                    )
                except AssertionError as exc:
                    passed = False
                    error = str(exc)
                    error_kind = "agent"
                except Exception as exc:
                    passed = False
                    error = f"{type(exc).__name__}: {exc}"
                    error_kind = classify_error_kind(exc)
                else:
                    passed = True
                    error = None

    duration_ms = (time.monotonic() - started) * 1000
    return TrialResult(
        trial=trial_index,
        passed=passed,
        error=error,
        duration_ms=duration_ms,
        model=model,
        error_kind=error_kind,
        cost_usd=round(tracker.cost_usd, 6) if tracker.cost_usd > 0 else None,
        llm_calls=tracker.calls,
    )


def validate_trials(trials: int) -> int:
    """Ensure a CI-gate trial count is a positive integer (>= 1)."""
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
        raise ValueError(f"trials must be a positive integer (>= 1), got {trials!r}")
    return trials


def run_case(
    case: RegressionCase,
    trials: int = 3,
    *,
    model: Optional[str] = None,
    timeout_s: Optional[float] = None,
    pricing: Optional[Dict[str, Tuple[float, float]]] = None,
) -> CaseRunResult:
    validate_trials(trials)
    trial_results = [
        run_trial(case, i, model=model, timeout_s=timeout_s, pricing=pricing)
        for i in range(trials)
    ]
    passes = sum(1 for t in trial_results if t.passed)
    infra_errors = sum(1 for t in trial_results if t.error_kind == "infrastructure")
    total_cost = round(sum(t.cost_usd or 0.0 for t in trial_results), 6)
    total_calls = sum(t.llm_calls for t in trial_results)
    return CaseRunResult(
        case_id=case.case_id,
        title=case.title,
        priority=case.priority,
        trials=trials,
        passes=passes,
        trial_results=trial_results,
        model=model,
        infra_errors=infra_errors,
        cost_usd=total_cost,
        llm_calls=total_calls,
    )
