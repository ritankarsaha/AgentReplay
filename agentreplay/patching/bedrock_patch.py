"""Record Bedrock Runtime calls at botocore's shared, generated-method seam.

Patch only the Runtime service; other boto3/aiobotocore clients are untouched.
Event streams are captured as callers consume them, not read ahead.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import math
import sys
import time
from datetime import date, datetime, time as datetime_time, timezone
from decimal import Decimal
from typing import Any, AsyncIterator, Callable, Dict, Iterator, Optional, Tuple

from .. import _state
from ..exporter import MAX_SPAN_BYTES
from ..typed_serialize import to_typed_json
from . import common

STREAM_FIELDS = {"ConverseStream": "stream", "InvokeModelWithResponseStream": "body"}
SUPPORTED_OPERATIONS = {"Converse", *STREAM_FIELDS}
MAX_CAPTURE_CHUNKS = 4096
_SPAN_OVERHEAD_BYTES = 2048
_TARGETS = (
    ("botocore.client", "BaseClient", False),
    ("aiobotocore.client", "AioBaseClient", True),
)
_saved: Dict[type, Callable] = {}


def bedrock_targets() -> Iterator[Tuple[type, bool]]:
    """Yield installed SDK classes; no AWS SDK dependency in the core package."""
    for module_name, class_name, is_async in _TARGETS:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        cls = getattr(module, class_name, None)
        # AioBaseClient must define its own async method, rather than merely
        # inherit the synchronous one.
        if cls is not None and "_make_api_call" in vars(cls):
            yield cls, is_async


def is_bedrock_runtime(client: Any) -> bool:
    return client.meta.service_model.service_name == "bedrock-runtime"


def call_site(operation: str) -> str:
    return {
        "Converse": "bedrock-runtime.converse",
        "ConverseStream": "bedrock-runtime.converse_stream",
        "InvokeModelWithResponseStream": "bedrock-runtime.invoke_model_with_response_stream",
    }[operation]


def _stable_native(value: Any) -> Any:
    """Only stable SDK data can participate in a strict fingerprint.

    In particular, don't stringify file handles or consume a request body on
    behalf of the caller. Reject literal reserved tags rather than decoding
    ordinary model data as a different Python type.
    """
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value) or "__agentreplay_type__" in value:
            raise TypeError("unsupported Bedrock mapping")
        return {key: _stable_native(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_stable_native(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_stable_native(item) for item in value)
    if isinstance(value, bytearray):
        return bytes(value)
    if value is None or isinstance(value, (str, bool, int, bytes, date, datetime_time)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return value
    raise TypeError("unsupported Bedrock value; use an in-memory body")


def _snapshot(value: Any) -> Any:
    snapshot = to_typed_json(_stable_native(value))
    json.dumps(snapshot, allow_nan=False)
    return snapshot


def request_payload(params: dict) -> dict:
    # Include native in-memory bytes, not boto's SigV4 headers or credentials.
    return _snapshot(params)


def _response_snapshot(response: dict) -> dict:
    # Transport headers are unnecessary to replay inference and may contain
    # arbitrary server-set cookies. Never edit the original live response.
    sanitized = dict(response)
    metadata = sanitized.get("ResponseMetadata")
    if isinstance(metadata, dict) and "HTTPHeaders" in metadata:
        sanitized["ResponseMetadata"] = {**metadata, "HTTPHeaders": {}}
    return _snapshot(sanitized)


def _safe_error(exc: Exception) -> dict:
    # AWS may include the original request or credentials in service-provided
    # error text. Preserve failure type and status, not arbitrary remote text.
    name = type(exc).__name__
    error = {"type": name, "message": f"Bedrock Runtime call failed ({name})"}
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        metadata = response.get("ResponseMetadata")
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if type(status) is int and 100 <= status <= 599:
            error["status"] = status
    return error


def _serialized_size(value: Any) -> int:
    return len(json.dumps(value, allow_nan=False))


class _Capture:
    def __init__(self, operation: str, params: dict) -> None:
        self.name = call_site(operation)
        self.config = _state.get_config()
        self.context = (_state.get_run_id(), _state.peek_parent_span_id())
        self.started_at = datetime.now(timezone.utc)
        self.start = time.perf_counter()
        self.request = request_payload(params)

    def finish(self, response: Optional[dict], error: Optional[Exception] = None) -> None:
        try:
            error_payload = _safe_error(error) if error is not None else None
            if error_payload is not None and self.config.redact is not None:
                error_payload = self.config.redact(error_payload)
            common.record_span(
                name=self.name,
                config=self.config,
                request_payload=self.request,
                response_payload=response,
                error_payload=error_payload,
                started_at=self.started_at,
                duration_ms=(time.perf_counter() - self.start) * 1000,
                context=self.context,
            )
        except Exception:
            print(f"agentreplay: failed to record span ({self.name})", file=sys.stderr)


class _EventCapture:
    def __init__(self, raw: Any, capture: _Capture, response: dict) -> None:
        self.raw = raw
        self.capture = capture
        self.response = response
        self.chunks: list = []
        self.done = False
        self.size = _serialized_size(capture.request) + _serialized_size(response) + _SPAN_OVERHEAD_BYTES
        self.failed = self.size >= MAX_SPAN_BYTES

    def add(self, event: dict) -> None:
        if self.done or self.failed:
            return
        try:
            # Snapshot before yielding, so mutation by the caller cannot
            # alter evidence already received from the SDK.
            snapshot = _snapshot(event)
            size = _serialized_size(snapshot) + 2
            if len(self.chunks) >= MAX_CAPTURE_CHUNKS or self.size + size > MAX_SPAN_BYTES:
                self.failed = True
                return
            self.size += size
            self.chunks.append(snapshot)
        except Exception:
            self.failed = True
            print("agentreplay: failed to capture Bedrock event", file=sys.stderr)

    def finish(self, complete: bool, error: Optional[Exception] = None) -> None:
        if self.done:
            return
        self.done = True
        self.capture.finish(
            {
                "streaming": True,
                "response": self.response,
                "chunks": self.chunks,
                "complete": complete and not self.failed,
                "capture_failed": self.failed,
            },
            error,
        )

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception as exc:
            self.finish(False, exc)
            raise
        else:
            self.finish(False)


class _SyncEventStream(_EventCapture):
    def __iter__(self) -> Iterator[dict]:
        try:
            for event in self.raw:
                self.add(event)
                yield event
        except Exception as exc:
            self.finish(False, exc)
            raise
        else:
            self.finish(True)


class _AsyncEventStream(_EventCapture):
    async def __aiter__(self) -> AsyncIterator[dict]:
        try:
            async for event in self.raw:
                self.add(event)
                yield event
        except asyncio.CancelledError:
            self.finish(False)
            raise
        except Exception as exc:
            self.finish(False, exc)
            raise
        else:
            self.finish(True)


def _record_response(capture: _Capture, operation: str, response: Any, is_async: bool) -> Any:
    try:
        field = STREAM_FIELDS.get(operation)
        if field is None:
            capture.finish(_response_snapshot(response))
        else:
            raw = response[field]
            metadata = _response_snapshot({k: v for k, v in response.items() if k != field})
            wrapper = _AsyncEventStream if is_async else _SyncEventStream
            response[field] = wrapper(raw, capture, metadata)
    except Exception:
        # A capture problem must not alter the result of a successful request.
        print(f"agentreplay: failed to capture response ({capture.name})", file=sys.stderr)
    return response


def _capture_for(client: Any, operation: str, params: dict) -> Optional[_Capture]:
    if (
        operation not in SUPPORTED_OPERATIONS
        or not is_bedrock_runtime(client)
        or not _state.is_initialized()
        or not _state.get_config().enabled
    ):
        return None
    try:
        return _Capture(operation, params)
    except Exception:
        print("agentreplay: failed to capture Bedrock request", file=sys.stderr)
        return None


def _wrap_sync(original: Callable) -> Callable:
    def patched(self: Any, operation_name: str, api_params: dict) -> Any:
        capture = _capture_for(self, operation_name, api_params)
        try:
            response = original(self, operation_name, api_params)
        except Exception as exc:
            if capture is not None:
                capture.finish(None, exc)
            raise
        if capture is None:
            return response
        return _record_response(capture, operation_name, response, False)

    return patched


def _wrap_async(original: Callable) -> Callable:
    async def patched(self: Any, operation_name: str, api_params: dict) -> Any:
        capture = _capture_for(self, operation_name, api_params)
        try:
            response = await original(self, operation_name, api_params)
        except Exception as exc:
            if capture is not None:
                capture.finish(None, exc)
            raise
        if capture is None:
            return response
        return _record_response(capture, operation_name, response, True)

    return patched


def patch_bedrock() -> bool:
    """Record boto3 and aiobotocore Bedrock Runtime; idempotent."""
    for cls, is_async in bedrock_targets():
        if cls in _saved:
            continue
        original = cls._make_api_call
        _saved[cls] = original
        cls._make_api_call = _wrap_async(original) if is_async else _wrap_sync(original)
    return bool(_saved)


def unpatch_bedrock() -> None:
    for cls, original in _saved.items():
        cls._make_api_call = original
    _saved.clear()
