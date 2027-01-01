"""Provider-specific typed, offline replay for generated Bedrock SDK methods."""

from __future__ import annotations

from typing import Any, AsyncIterator, Callable, Iterator

from ..patching.bedrock_patch import (
    STREAM_FIELDS,
    SUPPORTED_OPERATIONS,
    bedrock_targets,
    call_site,
    is_bedrock_runtime,
    request_payload,
)
from ..typed_serialize import from_typed_json
from .exceptions import ReplayError, ReplayedError
from .store import RecordedRun


def _decode_response(payload: Any) -> dict:
    try:
        response = from_typed_json(payload)
    except Exception:
        raise ReplayError("invalid typed Bedrock response") from None
    if not isinstance(response, dict):
        raise ReplayError("invalid typed Bedrock response")
    return response


class _ReplayEvents:
    def __init__(self, chunks: list, error: Any) -> None:
        self.chunks = iter(chunks)
        self.error = error
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def events(self) -> Iterator[dict]:
        while not self.closed:
            try:
                chunk = next(self.chunks)
            except StopIteration:
                self.close()
                if self.error is not None:
                    raise ReplayedError(self.error)
                return
            yield _decode_response(chunk)


class _ReplaySyncEvents(_ReplayEvents):
    def __iter__(self) -> Iterator[dict]:
        return self.events()


class _ReplayAsyncEvents(_ReplayEvents):
    async def __aiter__(self) -> AsyncIterator[dict]:
        for event in self.events():
            yield event


def _response(run: RecordedRun, resolver: Callable, operation: str, params: dict, is_async: bool) -> Any:
    if operation not in SUPPORTED_OPERATIONS:
        # A Runtime operation must never make an unrecorded inference request
        # while replaying, including operations added by future SDK versions.
        raise ReplayError(f"unsupported Bedrock Runtime operation in replay: {operation}")
    try:
        payload = request_payload(params)
    except Exception:
        raise ReplayError("could not normalize Bedrock request for offline replay") from None
    call = resolver(run, call_site(operation), payload)
    field = STREAM_FIELDS.get(operation)
    if field is None or call.output is None:
        if call.error is not None:
            raise ReplayedError(call.error)
        if not isinstance(call.output, dict):
            raise ReplayError(f"invalid recorded response at '{call_site(operation)}'")
        return _decode_response(call.output)

    output = call.output
    if (
        not isinstance(output, dict)
        or output.get("streaming") is not True
        or output.get("capture_failed", False) is not False
        or not isinstance(output.get("response"), dict)
        or not isinstance(output.get("chunks"), list)
        or not all(isinstance(chunk, dict) for chunk in output["chunks"])
        or not isinstance(output.get("complete"), bool)
        or (output["complete"] == (call.error is not None))
    ):
        raise ReplayError(f"incomplete or invalid recorded stream at '{call_site(operation)}'")
    response = _decode_response(output["response"])
    if field in response:
        raise ReplayError(f"invalid stream metadata at '{call_site(operation)}'")
    wrapper = _ReplayAsyncEvents if is_async else _ReplaySyncEvents
    response[field] = wrapper(output["chunks"], call.error)
    return response


def _wrap_sync(run: RecordedRun, resolver: Callable, original: Callable) -> Callable:
    def patched(self: Any, operation_name: str, api_params: dict) -> Any:
        if not is_bedrock_runtime(self):
            return original(self, operation_name, api_params)
        return _response(run, resolver, operation_name, api_params, False)

    return patched


def _wrap_async(run: RecordedRun, resolver: Callable, original: Callable) -> Callable:
    async def patched(self: Any, operation_name: str, api_params: dict) -> Any:
        if not is_bedrock_runtime(self):
            return await original(self, operation_name, api_params)
        return _response(run, resolver, operation_name, api_params, True)

    return patched


def install_replay(run: RecordedRun, resolver: Callable, saved: dict) -> None:
    """Register into the regular replay state machine for symmetric restoration."""
    for cls, is_async in bedrock_targets():
        original = cls._make_api_call
        saved[f"{cls.__module__}.{cls.__name__}._make_api_call"] = (
            cls, "_make_api_call", original,
        )
        cls._make_api_call = (
            _wrap_async(run, resolver, original) if is_async else _wrap_sync(run, resolver, original)
        )
