"""Reconstitute real Mistral response and event models, never call its transport."""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..patching import mistral_patch
from .exceptions import ReplayError, ReplayedError
from .store import RecordedCall, RecordedRun


class ReplayStream:
    def __init__(self, chunks: list[dict], error: Optional[dict]):
        self._chunks = iter(chunks)
        self._error = error
        self._closed = False

    def __iter__(self) -> ReplayStream:
        return self

    def __next__(self) -> Any:
        from mistralai.client.models import CompletionEvent

        if self._closed:
            raise StopIteration
        try:
            chunk = next(self._chunks)
        except StopIteration:
            self._closed = True
            if self._error is not None:
                raise ReplayedError(self._error) from None
            raise
        try:
            return CompletionEvent.model_validate(chunk)
        except Exception:
            raise ReplayError("invalid recorded Mistral stream event") from None

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> ReplayStream:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


class ReplayAsyncStream:
    def __init__(self, stream: ReplayStream):
        self._stream = stream

    def __aiter__(self) -> ReplayAsyncStream:
        return self

    async def __anext__(self) -> Any:
        try:
            return next(self._stream)
        except StopIteration:
            raise StopAsyncIteration from None

    async def close(self) -> None:
        self._stream.close()

    async def __aenter__(self) -> ReplayAsyncStream:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()


def _restore(call: RecordedCall, streaming: bool, is_async: bool) -> Any:
    if not streaming:
        if call.error is not None:
            raise ReplayedError(call.error)
        from mistralai.client.models import ChatCompletionResponse

        if not isinstance(call.output, dict):
            raise ReplayError("recorded Mistral response has no typed payload")
        try:
            return ChatCompletionResponse.model_validate(call.output)
        except Exception:
            raise ReplayError("invalid recorded Mistral response") from None
    if call.output is None and call.error is not None:
        raise ReplayedError(call.error)
    out = call.output
    if (not isinstance(out, dict) or out.get("streaming") is not True
            or not isinstance(out.get("chunks"), list) or out.get("truncated", False) is not False
            or not all(isinstance(chunk, dict) for chunk in out["chunks"])
            or not isinstance(out.get("complete"), bool)
            or out["complete"] == (call.error is not None)):
        raise ReplayError("cannot replay an incomplete Mistral stream; record through exhaustion")
    stream = ReplayStream(out["chunks"], call.error)
    return ReplayAsyncStream(stream) if is_async else stream


def wrap(name: str, is_async: bool, run: RecordedRun, resolve: Callable) -> Any:
    streaming = name == mistral_patch.STREAM

    def replay(args: tuple, kwargs: dict) -> Any:
        if args:
            raise ReplayError("Mistral chat methods require keyword arguments")
        try:
            payload = mistral_patch.request_payload(mistral_patch.forward_kwargs(kwargs), streaming)
        except Exception:
            raise ReplayError("could not normalize Mistral request for replay") from None
        call = resolve(run, name, payload)
        return _restore(call, streaming, is_async)

    if is_async:
        async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            return replay(args, kwargs)
    else:
        def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            return replay(args, kwargs)
    return wrapped
