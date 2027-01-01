"""AWS Bedrock recording patch (boto3/botocore sync, aiobotocore async).

Bedrock clients are generated dynamically by botocore, so there is no stable
Stainless resource class to patch. Every operation goes through
`BaseClient._make_api_call(operation_name, api_params)`; patching that single
dispatcher covers `invoke_model`, `converse` and their streaming variants
without touching credentials or transport. Non-Bedrock services pass through
untouched.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Optional, Tuple

from .. import _state
from . import common

SERVICE_NAME = "bedrock-runtime"

_OPERATIONS = {
    "InvokeModel": ("bedrock.invoke_model", False),
    "InvokeModelWithResponseStream": ("bedrock.invoke_model_with_response_stream", True),
    "Converse": ("bedrock.converse", False),
    "ConverseStream": ("bedrock.converse_stream", True),
}

# Fallback for fake/older boto3-style clients that don't expose botocore's
# `_make_api_call` dispatcher (also used by replay when botocore is absent).
METHOD_OPERATIONS = {
    "invoke_model": ("bedrock.invoke_model", False),
    "invoke_model_with_response_stream": ("bedrock.invoke_model_with_response_stream", True),
    "converse": ("bedrock.converse", False),
    "converse_stream": ("bedrock.converse_stream", True),
}

# Used by replay/client.py to patch the same dispatch points.
REPLAY_DISPATCH_TARGETS = (
    ("botocore.client", "BaseClient", False),
    ("aiobotocore.client", "AioBaseClient", True),
)

_saved: list = []
_original_sync: Optional[Any] = None
_original_async: Optional[Any] = None
_patched = False


def _service_name(client: Any) -> Optional[str]:
    meta = getattr(client, "meta", None)
    service_model = getattr(meta, "service_model", None)
    name = getattr(service_model, "service_name", None)
    if not name:
        for attr in ("_service_model", "service_model"):
            model = getattr(client, attr, None)
            name = getattr(model, "service_name", None)
            if name:
                break
    return name


def resolve_operation(client: Any, operation_name: Any) -> Optional[Tuple[str, bool]]:
    if _service_name(client) != SERVICE_NAME:
        return None
    if not isinstance(operation_name, str):
        return None
    return _OPERATIONS.get(operation_name)


def _normalize_body(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "replace")
    elif isinstance(value, str):
        text = value
    else:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def normalize_request(api_params: Any) -> dict:
    params = api_params if isinstance(api_params, dict) else {}
    payload = common.build_request_payload({k: v for k, v in params.items() if k != "body"})
    if "body" in params:
        decoded = _normalize_body(params["body"])
        payload["body"] = (
            decoded if decoded is not None else common.build_request_payload({"body": params["body"]})["body"]
        )
    return payload


def normalize_method_request(args: tuple, kwargs: dict) -> dict:
    payload = common.build_call_payload(args, {k: v for k, v in kwargs.items() if k != "body"})
    if "body" in kwargs:
        decoded = _normalize_body(kwargs["body"])
        payload["body"] = (
            decoded if decoded is not None else common.build_request_payload({"body": kwargs["body"]})["body"]
        )
    return payload


def normalize_response(response: Any, streaming: bool) -> Any:
    if streaming:
        return {"streaming": True}
    if isinstance(response, dict):
        payload = {}
        for key, value in response.items():
            if key == "body":
                decoded = _normalize_body(value)
                if decoded is None and hasattr(value, "read"):
                    # StreamingBody: snapshot without breaking the caller.
                    try:
                        raw = value.read()
                        try:
                            value.seek(0)
                        except Exception:
                            pass
                        decoded = _normalize_body(raw)
                    except Exception:
                        decoded = None
                payload[key] = decoded if decoded is not None else common.safe_serialize(value)
            else:
                payload[key] = common.safe_serialize(value)
        return payload
    return common.build_response_payload(response, streaming=False)


def _record(call_site: str, request_payload: dict, response: Any, error: Optional[Exception],
            started_at: datetime, start: float, streaming: bool) -> None:
    config = _state.get_config()
    duration_ms = (time.perf_counter() - start) * 1000
    if error is not None:
        common.record_span(
            name=call_site,
            config=config,
            request_payload=request_payload,
            response_payload=None,
            error_payload=common.build_error_payload(error),
            started_at=started_at,
            duration_ms=duration_ms,
        )
        return
    common.record_span(
        name=call_site,
        config=config,
        request_payload=request_payload,
        response_payload=normalize_response(response, streaming),
        error_payload=None,
        started_at=started_at,
        duration_ms=duration_ms,
    )


def _wrap_sync(original: Any) -> Any:
    def patched(self: Any, operation_name: Any, api_params: Any, *args: Any, **kwargs: Any) -> Any:
        resolved = resolve_operation(self, operation_name)
        if resolved is None or not _state.is_initialized() or not _state.get_config().enabled:
            return original(self, operation_name, api_params, *args, **kwargs)

        call_site, streaming = resolved
        request_payload = normalize_request(api_params)
        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        try:
            response = original(self, operation_name, api_params, *args, **kwargs)
        except Exception as exc:
            _record(call_site, request_payload, None, exc, started_at, start, streaming)
            raise
        _record(call_site, request_payload, response, None, started_at, start, streaming)
        return response

    return patched


def _wrap_async(original: Any) -> Any:
    async def patched(self: Any, operation_name: Any, api_params: Any, *args: Any, **kwargs: Any) -> Any:
        resolved = resolve_operation(self, operation_name)
        if resolved is None or not _state.is_initialized() or not _state.get_config().enabled:
            return await original(self, operation_name, api_params, *args, **kwargs)

        call_site, streaming = resolved
        request_payload = normalize_request(api_params)
        started_at = datetime.now(timezone.utc)
        start = time.perf_counter()
        try:
            response = await original(self, operation_name, api_params, *args, **kwargs)
        except Exception as exc:
            _record(call_site, request_payload, None, exc, started_at, start, streaming)
            raise
        _record(call_site, request_payload, response, None, started_at, start, streaming)
        return response

    return patched


def _wrap_client_instance(client: Any) -> bool:
    wrapped = False
    for method_name, (call_site, streaming) in METHOD_OPERATIONS.items():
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
            if not _state.is_initialized() or not _state.get_config().enabled:
                return _orig(*args, **kwargs)
            request_payload = normalize_method_request(args, kwargs)
            started_at = datetime.now(timezone.utc)
            start = time.perf_counter()
            try:
                response = _orig(*args, **kwargs)
            except Exception as exc:
                _record(_call_site, request_payload, None, exc, started_at, start, _streaming)
                raise
            _record(_call_site, request_payload, response, None, started_at, start, _streaming)
            return response

        try:
            setattr(client, method_name, patched)
        except Exception:
            continue
        _saved.append((client, method_name, original))
        wrapped = True
    return wrapped


def _patch_boto3_factory() -> bool:
    try:
        import boto3
    except ImportError:
        return False
    original_client = getattr(boto3, "client", None)
    if original_client is None or not callable(original_client):
        return False

    def patched_client(*args: Any, **kwargs: Any) -> Any:
        client = original_client(*args, **kwargs)
        _wrap_client_instance(client)
        return client

    _saved.append((boto3, "client", original_client))
    boto3.client = patched_client
    return True


def patch_bedrock() -> bool:
    """Patch botocore/aiobotocore Bedrock runtime dispatch. Idempotent."""
    global _original_sync, _original_async, _patched
    if _patched:
        return True
    if _saved:
        # Stale patch state after a test reset the module flag: restore first.
        for cls, method_name, original in _saved:
            setattr(cls, method_name, original)
        _saved.clear()

    for module_path, class_name, is_async in REPLAY_DISPATCH_TARGETS:
        try:
            module = __import__(module_path, fromlist=[class_name])
        except ImportError:
            continue
        cls = getattr(module, class_name, None)
        if cls is None:
            continue
        original = getattr(cls, "_make_api_call", None)
        if original is None or not callable(original):
            continue
        _saved.append((cls, "_make_api_call", original))
        wrapper = _wrap_async(original) if is_async else _wrap_sync(original)
        setattr(cls, "_make_api_call", wrapper)

    if not _saved and not _patch_boto3_factory():
        return False
    _patched = True
    return True


def unpatch_bedrock() -> None:
    global _patched
    for cls, method_name, original in _saved:
        setattr(cls, method_name, original)
    _saved.clear()
    _patched = False
