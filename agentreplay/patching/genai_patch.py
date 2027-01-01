"""Optional google-genai generate_content recording (unary and lazy streams)."""
from __future__ import annotations

import base64
import functools
import json
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from .. import _state
from ..config import Config
from ..exporter import MAX_SPAN_BYTES
from ..fingerprint import compute_fingerprint
from . import common

GENERATE = "google.genai.models.generate_content"
STREAM = "google.genai.models.generate_content_stream"
# Leave room for span metadata and delimiters in the existing 1 MB exporter limit.
MAX_STREAM_BYTES = MAX_SPAN_BYTES - 4096
MAX_STREAM_CHUNKS = 4096
# The SDK uses keyword-only public methods. Do not patch the underlying HTTP
# client or AFC/tool machinery; each user-visible generation gets one span.
TARGETS = (
    ("Models", "generate_content", GENERATE, False),
    ("AsyncModels", "generate_content", GENERATE, True),
    ("Models", "generate_content_stream", STREAM, False),
    ("AsyncModels", "generate_content_stream", STREAM, True),
)

_saved: Dict[Tuple[type, str], Callable] = {}


def _json_value(value: Any) -> Any:
    """Canonical JSON snapshot, not repr() (which can include object addresses)."""
    if hasattr(value, "model_dump"):
        return _json_value(value.model_dump(mode="json", exclude_none=True))
    if isinstance(value, bytes):
        # Same representation used by google-genai's Pydantic Blob types.
        return base64.urlsafe_b64encode(value).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("non-string JSON key")
        return {key: _json_value(item) for key, item in value.items()}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError("request contains a non-JSON value")


def request_payload(args: tuple, kwargs: dict) -> dict:
    """Shared recording/replay normalizer, excluding transport credentials.

    Validate config through the public SDK model so a typed config and
    equivalent dict fingerprint identically. Never serialise HTTP clients,
    headers, retries or timeouts. extra_body is different: it can alter the
    logical request, so preserve its fingerprint (never its raw body).
    """
    from google.genai.types import GenerateContentConfig

    if args:
        raise TypeError("google-genai generation methods are keyword-only")
    payload = {key: _json_value(value) for key, value in kwargs.items() if key != "config"}
    config = kwargs.get("config")
    if config is not None:
        if isinstance(config, dict):
            config = GenerateContentConfig.model_validate(config)
        normalized = _json_value(config.model_dump(mode="json", exclude_none=True, exclude={"http_options"}))
        http_options = getattr(config, "http_options", None)
        extra_body = getattr(http_options, "extra_body", None)
        if extra_body is not None:
            extra = _json_value(extra_body)
            json.dumps(extra, allow_nan=False)
            normalized["http_options"] = {"extra_body_fingerprint": compute_fingerprint({"extra_body": extra})}
        if normalized:
            payload["config"] = normalized
    # Reject non-finite floats and values which can't survive a trace JSON roundtrip.
    json.dumps(payload, allow_nan=False)
    return payload


def response_payload(response: Any) -> dict:
    # The transport response (including headers) is not model output.
    output = response.model_dump(mode="json", exclude={"sdk_http_response"}, exclude_none=True)
    json.dumps(output, allow_nan=False)
    return output


def _safe_error(exc: Exception) -> dict:
    """Record failure metadata without the provider's untrusted raw HTTP body."""
    from google.genai.errors import APIError

    kind = type(exc).__name__
    error = {"type": kind, "message": f"google-genai call failed ({kind})"}
    if isinstance(exc, APIError):
        code = getattr(exc, "code", None)
        status = getattr(exc, "status", None)
        if type(code) is int and 100 <= code <= 599:
            error["code"] = code
            error["message"] += f" HTTP {code}"
        # A remote could put arbitrary text here: keep only canonical statuses.
        if isinstance(status, str) and status in {
            "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED",
            "NOT_FOUND", "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED",
            "FAILED_PRECONDITION", "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED",
            "INTERNAL", "UNAVAILABLE", "DATA_LOSS", "UNAUTHENTICATED",
        }:
            error["status"] = status
            error["message"] += f" {status}"
    return error



def _warn(name: str) -> None:
    # No request/response data or exception repr in diagnostics.
    print(f"agentreplay: failed to record span ({name})", file=sys.stderr)


@dataclass
class _Capture:
    name: str
    config: Config
    payload: dict
    started_at: datetime
    start: float
    context: Tuple[str, Optional[str]]

    @classmethod
    def begin(cls, name: str, args: tuple, kwargs: dict) -> Optional[_Capture]:
        try:
            if not _state.is_initialized() or not _state.get_config().enabled:
                return None
            return cls(
                name, _state.get_config(), request_payload(args, kwargs),
                datetime.now(timezone.utc), time.perf_counter(),
                (_state.get_run_id(), _state.peek_parent_span_id()),
            )
        except Exception:
            # Unsupported inputs (e.g. arbitrary Python callables) still reach
            # the SDK unchanged; don't invent a non-deterministic fingerprint.
            _warn(name)
            return None

    def finish(self, output: Optional[dict], exc: Optional[Exception] = None) -> None:
        try:
            error = _safe_error(exc) if exc is not None else None
            if error is not None and self.config.redact is not None:
                error = self.config.redact(error)
            common.record_span(
                name=self.name, config=self.config, request_payload=self.payload,
                response_payload=output, error_payload=error, started_at=self.started_at,
                duration_ms=(time.perf_counter() - self.start) * 1000, context=self.context,
            )
        except Exception:
            _warn(self.name)

    def unary(self, response: Any) -> None:
        try:
            output = response_payload(response)
        except Exception:
            _warn(self.name)
        else:
            self.finish(output)


class _StreamCapture:
    """Save exactly the chunks delivered, never prefetch or record a fake success."""

    def __init__(self, capture: _Capture) -> None:
        self.capture = capture
        self.chunks: list = []
        self.recordable = True
        self.truncated = False
        self.size = len(json.dumps(capture.payload, allow_nan=False))

    def observe(self, chunk: Any) -> None:
        if self.recordable and not self.truncated:
            try:
                snapshot = response_payload(chunk)
                self.size += len(json.dumps(snapshot)) + 2
                if self.size > MAX_STREAM_BYTES or len(self.chunks) >= MAX_STREAM_CHUNKS:
                    self.truncated = True
                    print("agentreplay: google-genai stream exceeded capture budget", file=sys.stderr)
                    return
                self.chunks.append(snapshot)
            except Exception:
                self.recordable = False
                self.chunks.clear()
                _warn(self.capture.name)

    def finish(self, complete: bool, exc: Optional[Exception]) -> None:
        if self.recordable:
            output = {"streaming": True, "chunks": self.chunks, "complete": complete and not self.truncated}
            if self.truncated:
                output["truncated"] = True
            self.capture.finish(output, exc)


def _sync_stream(stream: Any, capture: _Capture) -> Any:
    # The public sync SDK returns a generator: the request begins on first
    # iteration, not construction. The replay matcher consumes in that order.
    # Keep original invocation run/parent, but timestamp actual consumption.
    capture.started_at = datetime.now(timezone.utc)
    capture.start = time.perf_counter()
    state = _StreamCapture(capture)
    complete = False
    error = None
    try:
        for chunk in stream:
            state.observe(chunk)
            yield chunk
        complete = True
    except Exception as exc:
        error = exc
        raise
    finally:
        # A partially consumed / explicitly closed generator is not replayable
        # as a completed model call. Record the observed prefix, then close.
        state.finish(complete, error)
        if not complete:
            close = getattr(stream, "close", None)
            if close is not None:
                # Cleanup must not mask an already-raised provider exception.
                if sys.exc_info()[0] not in (None, GeneratorExit):
                    with suppress(Exception):
                        close()
                else:
                    close()


async def _async_stream(stream: Any, capture: _Capture) -> Any:
    state = _StreamCapture(capture)
    complete = False
    error = None
    try:
        async for chunk in stream:
            state.observe(chunk)
            yield chunk
        complete = True
    except Exception as exc:
        error = exc
        raise
    finally:
        state.finish(complete, error)
        if not complete:
            close = getattr(stream, "aclose", None)
            if close is not None:
                if sys.exc_info()[0] not in (None, GeneratorExit):
                    with suppress(Exception):
                        await close()
                else:
                    await close()


def _wrap(name: str, original: Callable, is_async: bool) -> Callable:
    if is_async:
        @functools.wraps(original)
        async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            capture = _Capture.begin(name, args, kwargs)
            if capture is None:
                return await original(self, *args, **kwargs)
            try:
                result = await original(self, *args, **kwargs)
            except Exception as exc:
                capture.finish(None, exc)
                raise
            if name == STREAM:
                return _async_stream(result, capture)
            capture.unary(result)
            return result
    else:
        @functools.wraps(original)
        def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            capture = _Capture.begin(name, args, kwargs)
            if capture is None:
                return original(self, *args, **kwargs)
            try:
                result = original(self, *args, **kwargs)
            except Exception as exc:
                capture.finish(None, exc)
                raise
            if name == STREAM:
                return _sync_stream(result, capture)
            capture.unary(result)
            return result
    return patched


def patch_genai() -> bool:
    """Idempotently patch the official optional google-genai SDK, if installed."""
    if _saved:
        return True
    try:
        from google.genai import models
    except ImportError:
        return False
    for cls_name, method, name, is_async in TARGETS:
        cls = getattr(models, cls_name, None)
        original = getattr(cls, method, None)
        if callable(original):
            _saved[(cls, method)] = original
            setattr(cls, method, _wrap(name, original, is_async))
    return bool(_saved)


def unpatch_genai() -> None:
    """Restore the exact methods originally patched."""
    for (cls, method), original in _saved.items():
        setattr(cls, method, original)
    _saved.clear()
