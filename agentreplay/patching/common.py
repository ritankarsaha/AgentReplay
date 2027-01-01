from __future__ import annotations

import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .. import _state
from ..collector import get_collector
from ..config import Config
from ..fingerprint import compute_fingerprint
from ..serialize import safe_serialize
from ..span import Span

# Transport-level kwargs that aren't part of the logical request and would
# blow up the fingerprint/payload with non-serializable httpx objects.
# Shared across Anthropic and OpenAI SDKs (both Stainless-generated).
EXCLUDED_REQUEST_FIELDS = {"extra_headers", "extra_query", "extra_body", "timeout"}


def build_request_payload(kwargs: dict) -> dict:
    payload = {k: v for k, v in kwargs.items() if k not in EXCLUDED_REQUEST_FIELDS}
    return safe_serialize(payload)


def build_call_payload(args: tuple = (), kwargs: Optional[dict] = None, positional_names: tuple = ()) -> dict:
    """Normalise a provider call's positional + keyword arguments.

    Provider SDKs differ on whether inputs arrive positionally or by keyword
    (`google-genai` keywords, `mistralai`/`cohere` mostly keywords, Bedrock a
    raw dict). Mapping positional arguments onto their SDK parameter names
    keeps fingerprints and replay matching identical to keyword-style calls.
    """
    payload = build_request_payload(kwargs or {})
    if args:
        if positional_names:
            for name, value in zip(positional_names, args):
                if name not in payload:
                    payload[name] = safe_serialize(value)
            extra = list(args[len(positional_names):])
            if extra:
                payload["__args__"] = safe_serialize(extra)
        else:
            payload["__args__"] = safe_serialize(list(args))
    return payload


def build_response_payload(response: Any, streaming: bool) -> dict:
    if streaming:
        return {"streaming": True}

    for attr in ("model_dump", "to_dict", "dict"):
        method = getattr(response, attr, None)
        if callable(method):
            try:
                return safe_serialize(method())
            except TypeError:
                try:
                    return safe_serialize(method(mode="json"))
                except Exception:
                    pass
            except Exception:
                pass
    if isinstance(response, dict):
        return safe_serialize(response)
    if isinstance(response, (list, tuple)):
        return {"items": safe_serialize(list(response))}
    return {"value": str(response)}


def build_error_payload(exc: Exception) -> dict:
    return {"type": type(exc).__name__, "message": str(exc)}


def record_span(
    *,
    name: str,
    config: Config,
    request_payload: dict,
    response_payload: Optional[dict],
    error_payload: Optional[dict],
    started_at: datetime,
    duration_ms: float,
) -> None:
    try:
        fingerprint = compute_fingerprint(request_payload)

        recorded_input = request_payload
        recorded_output = response_payload
        if config.redact is not None:
            if recorded_input is not None:
                recorded_input = config.redact(recorded_input)
            if recorded_output is not None:
                recorded_output = config.redact(recorded_output)

        span = Span(
            id=str(uuid.uuid4()),
            run_id=_state.get_run_id(),
            parent_id=_state.peek_parent_span_id(),
            type="llm",
            name=name,
            input=recorded_input,
            output=recorded_output,
            error=error_payload,
            started_at=started_at,
            duration_ms=duration_ms,
            fingerprint=fingerprint,
        )
        get_collector().add(span)
    except Exception:
        # Recording must never break the host application.
        print(f"agentreplay: failed to record span ({name})", file=sys.stderr)


def wrap_sync_create(
    name: str,
    original: Callable,
    *,
    streaming: bool = False,
    positional_names: tuple = (),
    request_normalizer: Optional[Callable[[tuple, dict], dict]] = None,
    response_normalizer: Optional[Callable[[Any, bool], Any]] = None,
) -> Callable:
    """Wrap a synchronous client method to record an LLM span."""

    def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not _state.is_initialized() or not _state.get_config().enabled:
            return original(self, *args, **kwargs)

        config = _state.get_config()
        request_payload = (
            request_normalizer(args, kwargs)
            if request_normalizer is not None
            else build_call_payload(args, kwargs, positional_names)
        )
        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()

        try:
            response = original(self, *args, **kwargs)
        except Exception as exc:
            duration_ms = (time.perf_counter() - start) * 1000
            record_span(
                name=name,
                config=config,
                request_payload=request_payload,
                response_payload=None,
                error_payload=build_error_payload(exc),
                started_at=started_at,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = (time.perf_counter() - start) * 1000
        is_streaming = streaming or bool(kwargs.get("stream"))
        response_payload = (
            response_normalizer(response, is_streaming)
            if response_normalizer is not None
            else build_response_payload(response, streaming=is_streaming)
        )
        record_span(
            name=name,
            config=config,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=None,
            started_at=started_at,
            duration_ms=duration_ms,
        )
        return response

    return patched


def wrap_async_create(
    name: str,
    original: Callable,
    *,
    streaming: bool = False,
    positional_names: tuple = (),
    request_normalizer: Optional[Callable[[tuple, dict], dict]] = None,
    response_normalizer: Optional[Callable[[Any, bool], Any]] = None,
) -> Callable:
    """Wrap an async client method to record an LLM span."""

    async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not _state.is_initialized() or not _state.get_config().enabled:
            return await original(self, *args, **kwargs)

        config = _state.get_config()
        request_payload = (
            request_normalizer(args, kwargs)
            if request_normalizer is not None
            else build_call_payload(args, kwargs, positional_names)
        )
        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()

        try:
            response = await original(self, *args, **kwargs)
        except Exception as exc:
            duration_ms = (time.perf_counter() - start) * 1000
            record_span(
                name=name,
                config=config,
                request_payload=request_payload,
                response_payload=None,
                error_payload=build_error_payload(exc),
                started_at=started_at,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = (time.perf_counter() - start) * 1000
        is_streaming = streaming or bool(kwargs.get("stream"))
        response_payload = (
            response_normalizer(response, is_streaming)
            if response_normalizer is not None
            else build_response_payload(response, streaming=is_streaming)
        )
        record_span(
            name=name,
            config=config,
            request_payload=request_payload,
            response_payload=response_payload,
            error_payload=None,
            started_at=started_at,
            duration_ms=duration_ms,
        )
        return response

    return patched
