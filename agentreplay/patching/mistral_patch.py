"""Native Mistral 2.x chat recording; no Mistral dependency at SDK import."""
from __future__ import annotations

import functools
import json
import math
import sys
import time
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any, Optional

from .. import _state
from ..exporter import MAX_SPAN_BYTES
from . import common

COMPLETE = "mistral.chat.complete"
STREAM = "mistral.chat.stream"
METHODS = {"complete": (COMPLETE, False), "complete_async": (COMPLETE, True),
           "stream": (STREAM, False), "stream_async": (STREAM, True)}
MAX_STREAM_CHUNKS = 4096
STREAM_METADATA_RESERVE = 4096
TRANSPORT_FIELDS = {"http_headers", "retries", "server_url", "timeout_ms"}
_saved: dict[str, Any] = {}
_chat: Optional[type] = None


def forward_kwargs(kwargs: dict) -> dict:
    """Snapshot one-shot SDK request iterables so normalization does not consume them twice."""
    forwarded = dict(kwargs)
    for name in ("messages", "tools", "guardrails"):
        value = forwarded.get(name)
        if isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping, list, tuple)):
            forwarded[name] = list(value)
    return forwarded


def _reject_nonfinite(value: Any) -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite Mistral request/response value")
    if isinstance(value, dict):
        for child in value.values():
            _reject_nonfinite(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _reject_nonfinite(child)


def _json_model_payload(model: Any) -> dict:
    # Pydantic's JSON mode can map NaN/Infinity to null. Do not let invalid
    # values collide with an explicitly supplied null in strict fingerprints.
    _reject_nonfinite(model.model_dump(mode="python", by_alias=True))
    value = model.model_dump(mode="json", by_alias=True)
    json.dumps(value, allow_nan=False)
    return value


def request_payload(kwargs: dict, streaming: bool) -> dict:
    # The generated SDK's request models normalize typed and dictionary messages
    # to the same JSON wire representation, including the default role and stream flag.
    from mistralai.client.models import ChatCompletionRequest, ChatCompletionStreamRequest

    model = ChatCompletionStreamRequest if streaming else ChatCompletionRequest
    request = {k: v for k, v in kwargs.items() if k not in TRANSPORT_FIELDS}
    if request.keys() - model.model_fields.keys():
        raise TypeError("unsupported Mistral request arguments")
    return _json_model_payload(model.model_validate(request))


def _error_payload(error: Exception) -> dict:
    # Mistral's HTTP exceptions stringify the entire response body. The server
    # may echo arbitrary request data or credentials, so retain type/status but
    # do not duplicate that unredacted body into the trace.
    response = getattr(error, "raw_response", None)
    if response is not None and isinstance(getattr(response, "status_code", None), int):
        return {"type": type(error).__name__, "message": f"Mistral HTTP {response.status_code}"}
    return {"type": type(error).__name__, "message": "Mistral request or stream failed"}


class Capture:
    def __init__(self, name: str, payload: dict):
        self.name = name
        self.payload = payload
        self.config = _state.get_config()
        self.context = (_state.get_run_id(), _state.peek_parent_span_id())
        self.started_at = datetime.now(timezone.utc)
        self.start = time.perf_counter()
        self.chunks: list[dict] = []
        self.done = False
        self.valid = True
        self.truncated = False
        self.bytes_left = MAX_SPAN_BYTES - STREAM_METADATA_RESERVE - len(json.dumps(payload, allow_nan=False))
        if self.bytes_left < 0:
            raise ValueError("Mistral request exceeds span budget")

    def finish(self, output: Optional[dict], error: Optional[Exception] = None) -> None:
        if self.done:
            return
        self.done = True
        if not self.valid:
            return
        try:
            error_payload = _error_payload(error) if error is not None else None
            if error_payload is not None and self.config.redact is not None:
                error_payload = self.config.redact(error_payload)
            common.record_span(name=self.name, config=self.config, request_payload=self.payload,
                               response_payload=output, error_payload=error_payload,
                               started_at=self.started_at,
                               duration_ms=(time.perf_counter() - self.start) * 1000,
                               context=self.context)
        except Exception:
            print("agentreplay: failed to record Mistral span", file=sys.stderr)

    def add(self, response: Any) -> None:
        # Do not turn a serialization problem into a failed live provider request.
        try:
            if self.truncated:
                return
            if len(self.chunks) >= MAX_STREAM_CHUNKS:
                self.truncated = True
                return
            chunk = _json_model_payload(response)
            size = len(json.dumps(chunk, allow_nan=False)) + 2
            if size > self.bytes_left:
                self.truncated = True
                return
            self.bytes_left -= size
            self.chunks.append(chunk)
        except Exception:
            self.valid = False
            print("agentreplay: failed to serialize Mistral stream event", file=sys.stderr)

    def response(self, response: Any) -> None:
        try:
            output = _json_model_payload(response)
            if len(json.dumps(output, allow_nan=False)) > self.bytes_left:
                raise ValueError("Mistral response exceeds span budget")
            self.finish(output)
        except Exception:
            print("agentreplay: failed to serialize Mistral response", file=sys.stderr)

    def stream(self, complete: bool, error: Optional[Exception] = None) -> None:
        output = {"streaming": True, "chunks": self.chunks,
                  "complete": complete and not self.truncated}
        if self.truncated:
            output["truncated"] = True
        self.finish(output, error)


class RecordingStream:
    """Observe the real SDK iterator lazily and preserve its close/context protocol."""

    def __init__(self, source: Any, capture: Capture):
        self._source = source
        self._capture = capture

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def __iter__(self) -> RecordingStream:
        return self

    def __next__(self) -> Any:
        try:
            event = next(self._source)
        except StopIteration:
            self._capture.stream(complete=True)
            raise
        except Exception as exc:
            self._capture.stream(complete=False, error=exc)
            raise
        self._capture.add(event)
        return event

    def close(self) -> None:
        try:
            self._source.close()
        except Exception as exc:
            self._capture.stream(complete=False, error=exc)
            raise
        finally:
            self._capture.stream(complete=False)

    def __enter__(self) -> RecordingStream:
        self._source.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        try:
            return self._source.__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._capture.stream(complete=False)


class RecordingAsyncStream:
    def __init__(self, source: Any, capture: Capture):
        self._source = source
        self._capture = capture

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)

    def __aiter__(self) -> RecordingAsyncStream:
        return self

    async def __anext__(self) -> Any:
        try:
            event = await self._source.__anext__()
        except StopAsyncIteration:
            self._capture.stream(complete=True)
            raise
        except Exception as exc:
            self._capture.stream(complete=False, error=exc)
            raise
        self._capture.add(event)
        return event

    async def close(self) -> None:
        try:
            await self._source.close()
        except Exception as exc:
            self._capture.stream(complete=False, error=exc)
            raise
        finally:
            self._capture.stream(complete=False)

    async def __aenter__(self) -> RecordingAsyncStream:
        await self._source.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        try:
            return await self._source.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            self._capture.stream(complete=False)


def _capture(name: str, args: tuple, kwargs: dict) -> Optional[Capture]:
    if args:
        return None  # The SDK owns validation of its keyword-only interface.
    try:
        return Capture(name, request_payload(kwargs, name == STREAM))
    except Exception:
        print("agentreplay: unsupported Mistral request; recording skipped", file=sys.stderr)
        return None


def _wrap(name: str, is_async: bool, original: Any) -> Any:
    def prepare(args: tuple, kwargs: dict) -> tuple[dict, Optional[Capture]]:
        if not _state.is_initialized() or not _state.get_config().enabled:
            return kwargs, None
        forwarded = forward_kwargs(kwargs)
        return forwarded, _capture(name, args, forwarded)

    if is_async:
        @functools.wraps(original)
        async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            forwarded, capture = prepare(args, kwargs)
            try:
                result = await original(self, *args, **forwarded)
            except Exception as exc:
                if capture is not None:
                    capture.finish(None, exc)
                raise
            if capture is None:
                return result
            if name == STREAM:
                return RecordingAsyncStream(result, capture)
            capture.response(result)
            return result
    else:
        @functools.wraps(original)
        def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            forwarded, capture = prepare(args, kwargs)
            try:
                result = original(self, *args, **forwarded)
            except Exception as exc:
                if capture is not None:
                    capture.finish(None, exc)
                raise
            if capture is None:
                return result
            if name == STREAM:
                return RecordingStream(result, capture)
            capture.response(result)
            return result
    return patched


def patch_mistral() -> bool:
    """Patch official Mistral 2.x chat methods, or no-op if not installed."""
    global _chat
    if _saved:
        return True
    try:
        from mistralai.client.chat import Chat
    except ImportError:
        return False
    if not all(hasattr(Chat, method) for method in METHODS):
        return False
    _chat = Chat
    for method, (name, is_async) in METHODS.items():
        original = getattr(Chat, method)
        _saved[method] = original
        setattr(Chat, method, _wrap(name, is_async, original))
    return True


def unpatch_mistral() -> None:
    global _chat
    if _chat is not None:
        for method, original in _saved.items():
            setattr(_chat, method, original)
    _saved.clear()
    _chat = None
