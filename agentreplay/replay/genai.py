"""Strictly offline reconstruction of optional Google GenAI responses and chunks."""
from __future__ import annotations

from typing import Any, Callable

from ..patching import genai_patch
from .exceptions import ReplayError, ReplayedError


def _response(payload: Any) -> Any:
    from google.genai.types import GenerateContentResponse

    if not isinstance(payload, dict):
        raise ReplayError("invalid recorded google-genai response")
    try:
        return GenerateContentResponse.model_validate(payload)
    except Exception:
        raise ReplayError("cannot reconstruct recorded google-genai response") from None


def _resolve(resolve_call: Callable, run: Any, call_site: str, args: tuple, kwargs: dict) -> Any:
    try:
        payload = genai_patch.request_payload(args, kwargs)
    except Exception:
        raise ReplayError("cannot normalize google-genai request for offline replay") from None
    return resolve_call(run, call_site, payload)


def _chunks(call: Any) -> list:
    if call.output is None and call.error is not None:
        raise ReplayedError(call.error)
    output = call.output
    if not isinstance(output, dict) or output.get("streaming") is not True or not isinstance(output.get("chunks"), list):
        raise ReplayError("invalid recorded google-genai stream (missing captured chunks)")
    if not all(isinstance(chunk, dict) for chunk in output["chunks"]):
        raise ReplayError("invalid recorded google-genai stream chunks")
    if output.get("truncated", False) is not False:
        raise ReplayError("cannot replay a truncated google-genai stream")
    if not isinstance(output.get("complete"), bool):
        raise ReplayError("invalid recorded google-genai stream completion flag")
    if output.get("complete") is True and call.error is not None:
        raise ReplayError("invalid recorded google-genai stream (complete with error)")
    if output.get("complete") is not True and call.error is None:
        raise ReplayError("cannot replay an incomplete google-genai stream")
    return output["chunks"]


def wrap(call_site: str, run: Any, is_async: bool, resolve_call: Callable) -> Callable:
    """Same call sites as the recorder; never retain/call a live SDK method."""
    if call_site == genai_patch.STREAM:
        if is_async:
            async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
                call = _resolve(resolve_call, run, call_site, args, kwargs)
                chunks = _chunks(call)

                async def stream() -> Any:
                    for chunk in chunks:
                        yield _response(chunk)
                    if call.error is not None:
                        raise ReplayedError(call.error)

                return stream()
        else:
            def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
                call = _resolve(resolve_call, run, call_site, args, kwargs)
                for chunk in _chunks(call):
                    yield _response(chunk)
                if call.error is not None:
                    raise ReplayedError(call.error)
    elif is_async:
        async def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            call = _resolve(resolve_call, run, call_site, args, kwargs)
            if call.error is not None:
                raise ReplayedError(call.error)
            return _response(call.output)
    else:
        def patched(self: Any, *args: Any, **kwargs: Any) -> Any:
            call = _resolve(resolve_call, run, call_site, args, kwargs)
            if call.error is not None:
                raise ReplayedError(call.error)
            return _response(call.output)
    return patched
