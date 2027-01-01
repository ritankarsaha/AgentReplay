"""Offline contracts through the actual Mistral SDK, not mocked adapter methods."""
import json

import httpx
import pytest

import agentreplay
from agentreplay import _state, patching
from agentreplay.replay import ReplayDivergence, ReplayError, ReplayedError, replay_mode

pytest.importorskip("mistralai.client")
from mistralai.client import Mistral
from mistralai.client.chat import Chat
from mistralai.client.models import ChatCompletionResponse, CompletionEvent, UserMessage


SYNTHETIC_KEY = "fake-sdk-key"
PARAMS = {"model": "mistral-test", "messages": [{"role": "user", "content": "hello"}]}
CHAT_OUTPUT = {
    "id": "offline-completion", "object": "chat.completion", "created": 1,
    "model": "mistral-test", "choices": [{"index": 0,
        "message": {"role": "assistant", "content": "hello back"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}
EVENTS = [
    {"id": "offline-stream", "model": "mistral-test", "choices": [
        {"index": 0, "delta": {"role": "assistant", "content": "hello"}, "finish_reason": None}]},
    {"id": "offline-stream", "model": "mistral-test", "choices": [
        {"index": 0, "delta": {"content": " back"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
]


class SSEBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, *, fail=False):
        self.read = 0
        self.closed = False
        self.fail = fail

    def __iter__(self):
        for event in EVENTS:
            self.read += 1
            yield ("data: " + json.dumps(event) + "\n\n").encode()
            if self.fail:
                raise httpx.ReadError("synthetic stream interruption")
        yield b"data: [DONE]\n\n"

    async def __aiter__(self):
        for chunk in self:
            yield chunk

    def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True


@pytest.fixture
async def sdk():
    calls = []
    state = {"allow": True, "startup_error": False, "midstream_error": False, "body": None}

    def handle(request):
        assert state["allow"], "replay must not hit even the fake server"
        payload = json.loads(request.content)
        calls.append(payload)
        if state["startup_error"]:
            return httpx.Response(400, json={"message": "synthetic bad request"})
        if payload["stream"]:
            body = SSEBody(fail=state["midstream_error"])
            state["body"] = body
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=body)
        return httpx.Response(200, json=CHAT_OUTPUT)

    transport = httpx.MockTransport(handle)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as async_client:
        with httpx.Client(transport=transport, trust_env=False) as client:
            yield Mistral(api_key=SYNTHETIC_KEY, client=client, async_client=async_client), calls, state
    agentreplay.shutdown()
    patching.unpatch_all()


def begin_record():
    agentreplay.init(api_key="fake-recorder-key", project_id="offline")


def finish_record(state):
    spans = agentreplay.get_recorded_spans()
    patching.unpatch_all()
    state["allow"] = False
    return spans


def test_native_mistral_complete_record_strict_replay(sdk):
    client, calls, state = sdk
    begin_record()
    result = client.chat.complete(**PARAMS, http_headers={"x-dummy": "synthetic-header"}, timeout_ms=600)
    spans = finish_record(state)
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "mistral.chat.complete"
    assert span.input == calls[0]
    assert span.output == result.model_dump(mode="json", by_alias=True)
    assert "synthetic-header" not in json.dumps(span.to_dict())
    assert SYNTHETIC_KEY not in json.dumps(span.to_dict())
    with replay_mode(spans, strict_matching=True) as session:
        actual = client.chat.complete(model=PARAMS["model"], messages=[UserMessage(content="hello")])
        assert isinstance(actual, ChatCompletionResponse)
        assert actual == result
        assert session.remaining_count() == 0
    assert len(calls) == 1


async def test_native_mistral_async_complete_and_divergence(sdk):
    client, calls, state = sdk
    begin_record()
    result = await client.chat.complete_async(**PARAMS)
    spans = finish_record(state)
    assert len(spans) == 1
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayDivergence):
            await client.chat.complete_async(**{**PARAMS, "temperature": 0.6})
        assert await client.chat.complete_async(**PARAMS) == result
    assert len(calls) == 1


def test_native_mistral_stream_is_lazy_and_replays_typed_events(sdk):
    client, calls, state = sdk
    begin_record()
    with client.chat.stream(**PARAMS) as live:
        assert state["body"].read == 0
        first = next(live)
        assert state["body"].read == 1
        events = [first, *live]
    assert state["body"].closed
    spans = finish_record(state)
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "mistral.chat.stream"
    assert span.output == {"streaming": True, "chunks": [e.model_dump(mode="json", by_alias=True) for e in events],
                           "complete": True}
    with replay_mode(spans, strict_matching=True) as session:
        with client.chat.stream(**PARAMS) as replayed:
            actual = list(replayed)
        assert actual == events and all(isinstance(e, CompletionEvent) for e in actual)
        assert session.remaining_count() == 0
    assert len(calls) == 1


async def test_native_mistral_async_stream_replays_offline(sdk):
    client, calls, state = sdk
    begin_record()
    async with await client.chat.stream_async(**PARAMS) as live:
        assert state["body"].read == 0
        events = [event async for event in live]
    assert state["body"].closed
    spans = finish_record(state)
    assert len(spans) == 1
    with replay_mode(spans, strict_matching=True) as session:
        async with await client.chat.stream_async(**PARAMS) as offline:
            actual = [event async for event in offline]
        assert actual == events
        assert session.remaining_count() == 0
    assert len(calls) == 1


def test_partial_stream_is_not_replayable(sdk):
    client, calls, state = sdk
    begin_record()
    with client.chat.stream(**PARAMS) as stream:
        next(stream)
    assert state["body"].closed
    spans = finish_record(state)
    assert len(spans) == 1
    assert spans[0].output["complete"] is False
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayError, match="incomplete"):
            client.chat.stream(**PARAMS)
    assert len(calls) == 1


def test_stream_midway_error_replays_prefix_then_error(sdk):
    client, calls, state = sdk
    state["midstream_error"] = True
    begin_record()
    with client.chat.stream(**PARAMS) as stream:
        first = next(stream)
        with pytest.raises(httpx.ReadError):
            next(stream)
    spans = finish_record(state)
    assert len(spans) == 1
    assert spans[0].error["type"] == "ReadError"
    with replay_mode(spans, strict_matching=True):
        with client.chat.stream(**PARAMS) as stream:
            assert next(stream) == first
            with pytest.raises(ReplayedError):
                next(stream)
    assert len(calls) == 1


def test_startup_failure_is_replayed_before_iteration(sdk):
    client, calls, state = sdk
    state["startup_error"] = True
    begin_record()
    with pytest.raises(Exception, match="synthetic bad request"):
        client.chat.stream(**PARAMS)
    spans = finish_record(state)
    assert len(spans) == 1 and spans[0].output is None and spans[0].error
    assert "synthetic bad request" not in json.dumps(spans[0].to_dict())
    assert "HTTP 400" in spans[0].error["message"]
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayedError):
            client.chat.stream(**PARAMS)
    assert len(calls) == 1


def test_recording_context_belongs_to_stream_start(sdk):
    client, _, state = sdk
    begin_record()
    _state.push_parent_span_id("parent-at-start")
    stream = client.chat.stream(**PARAMS)
    _state.pop_parent_span_id("parent-at-start")
    _state.push_parent_span_id("parent-at-read")
    try:
        with stream:
            list(stream)
    finally:
        _state.pop_parent_span_id("parent-at-read")
    spans = finish_record(state)
    assert len(spans) == 1
    assert spans[0].parent_id == "parent-at-start"


def test_disabled_and_unpatch_restore_original_methods(sdk):
    client, calls, _ = sdk
    originals = tuple(getattr(Chat, name) for name in ("complete", "complete_async", "stream", "stream_async"))
    agentreplay.init(enabled=False)
    assert client.chat.complete(**PARAMS).choices[0].message.content == "hello back"
    assert len(calls) == 1
    assert not agentreplay.get_recorded_spans()
    patching.unpatch_all()
    assert tuple(getattr(Chat, name) for name in ("complete", "complete_async", "stream", "stream_async")) == originals


def test_generator_request_sent_once_and_redaction(sdk):
    client, calls, state = sdk
    agentreplay.init(api_key="fake-recorder-key", redact=agentreplay.redact_fields(["content"]))
    client.chat.complete(model=PARAMS["model"], messages=(m for m in PARAMS["messages"]))
    spans = finish_record(state)
    assert calls[0]["messages"] == PARAMS["messages"]
    assert len(spans) == 1
    assert spans[0].input["messages"][0]["content"] != "hello"
    assert spans[0].output["choices"][0]["message"]["content"] != "hello back"


async def test_async_midstream_error_and_close(sdk):
    client, calls, state = sdk
    begin_record()
    state["midstream_error"] = True
    async with await client.chat.stream_async(**PARAMS) as stream:
        first = await stream.__anext__()
        with pytest.raises(httpx.ReadError):
            await stream.__anext__()
    assert state["body"].closed
    spans = finish_record(state)
    assert len(spans) == 1
    with replay_mode(spans, strict_matching=True):
        async with await client.chat.stream_async(**PARAMS) as stream:
            assert await stream.__anext__() == first
            with pytest.raises(ReplayedError):
                await stream.__anext__()
    assert len(calls) == 1


def test_stream_transport_fields_and_redaction(sdk):
    client, calls, state = sdk
    agentreplay.init(api_key="fake-recorder-key", redact=agentreplay.redact_fields(["content"]))
    with client.chat.stream(**PARAMS, http_headers={"x-dummy": "sensitive-header"}) as stream:
        list(stream)
    spans = finish_record(state)
    assert len(spans) == 1
    saved = json.dumps(spans[0].to_dict())
    assert "sensitive-header" not in saved and SYNTHETIC_KEY not in saved
    assert spans[0].input["messages"][0]["content"] != "hello"
    assert spans[0].output["chunks"][0]["data"]["choices"][0]["delta"]["content"] != "hello"
    assert len(calls) == 1


def test_replay_stream_unknown_request_fails_without_network(sdk):
    client, calls, state = sdk
    begin_record()
    with client.chat.stream(**PARAMS) as stream:
        list(stream)
    spans = finish_record(state)
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayDivergence):
            client.chat.stream(**{**PARAMS, "temperature": 0.3})
        with pytest.raises(ReplayError):
            client.chat.stream(**PARAMS, unsupported_argument=True)
        with client.chat.stream(**PARAMS) as stream:
            assert len(list(stream)) == 2
    assert len(calls) == 1


def test_mistral_patch_idempotent_and_missing_optional_import(monkeypatch):
    import sys
    from agentreplay.patching import mistral_patch

    before = Chat.complete
    assert mistral_patch.patch_mistral()
    wrapped = Chat.complete
    assert wrapped is not before
    assert mistral_patch.patch_mistral() and Chat.complete is wrapped
    mistral_patch.unpatch_mistral()
    assert Chat.complete is before
    monkeypatch.setitem(sys.modules, "mistralai.client.chat", None)
    assert mistral_patch.patch_mistral() is False
    assert Chat.complete is before



def test_stream_budget_preserves_live_events_but_refuses_truncated_replay(sdk, monkeypatch):
    from agentreplay.patching import mistral_patch
    client, calls, state = sdk
    monkeypatch.setattr(mistral_patch, "MAX_STREAM_CHUNKS", 1)
    begin_record()
    with client.chat.stream(**PARAMS) as stream:
        actual = list(stream)
    assert len(actual) == 2
    spans = finish_record(state)
    assert len(spans) == 1 and spans[0].output["truncated"] is True
    assert len(spans[0].output["chunks"]) == 1
    assert spans[0].output["complete"] is False
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayError, match="incomplete"):
            client.chat.stream(**PARAMS)
    assert len(calls) == 1


def test_nonfinite_request_never_aliases_explicit_null_in_replay(sdk):
    client, calls, state = sdk
    begin_record()
    client.chat.complete(**PARAMS, temperature=None)
    spans = finish_record(state)
    assert len(spans) == 1
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayError, match="normalize"):
            client.chat.complete(**PARAMS, temperature=float("nan"))
        client.chat.complete(**PARAMS, temperature=None)
    assert len(calls) == 1


def test_stream_byte_budget_refuses_capture_without_interrupting_sdk(sdk, monkeypatch):
    from agentreplay.patching import mistral_patch
    client, calls, state = sdk
    # Room for request metadata only, not the first actual SDK stream event.
    monkeypatch.setattr(mistral_patch, "MAX_SPAN_BYTES", mistral_patch.STREAM_METADATA_RESERVE + 128)
    begin_record()
    with client.chat.stream(**PARAMS) as stream:
        assert len(list(stream)) == 2
    spans = finish_record(state)
    assert len(spans) == 1
    assert spans[0].output == {"streaming": True, "chunks": [], "complete": False, "truncated": True}
    with replay_mode(spans, strict_matching=True):
        with pytest.raises(ReplayError, match="incomplete"):
            client.chat.stream(**PARAMS)
    assert len(calls) == 1
