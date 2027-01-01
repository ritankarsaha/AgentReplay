"""Real boto3/aiobotocore methods against a loopback fake Bedrock Runtime.

The server uses synthetic data and credentials. Replay happens after the
server stops, and the SDK transport is explicitly replaced with a tripwire.
"""

from __future__ import annotations

import asyncio
import copy
import json
import struct
import threading
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agentreplay
from agentreplay import _state
from agentreplay.patching import unpatch_all
from agentreplay.patching.bedrock_patch import patch_bedrock, unpatch_bedrock
from agentreplay.replay import ReplayDivergence, ReplayError, ReplayedError, replay_mode

boto3 = pytest.importorskip("boto3")
aiobotocore_session = pytest.importorskip("aiobotocore.session")
from aiobotocore.client import AioBaseClient
from botocore.client import BaseClient
from botocore.config import Config


REQUEST = {"modelId": "test-model", "messages": [{"role": "user", "content": [{"text": "Hi"}]}]}
RESPONSE = {
    "output": {"message": {"role": "assistant", "content": [{"text": "Hello"}]}},
    "stopReason": "end_turn",
    "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
    "metrics": {"latencyMs": 3},
}
EVENTS = [
    {"messageStart": {"role": "assistant"}},
    {"contentBlockDelta": {"delta": {"text": "Hel"}, "contentBlockIndex": 0}},
    {"contentBlockDelta": {"delta": {"text": "lo"}, "contentBlockIndex": 0}},
    {"contentBlockStop": {"contentBlockIndex": 0}},
    {"messageStop": {"stopReason": "end_turn"}},
    {"metadata": {"usage": RESPONSE["usage"], "metrics": RESPONSE["metrics"]}},
]


@pytest.fixture(autouse=True)
def _isolated_aws_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "empty-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "empty-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def _wire_event(event_type, data, *, message_type="event"):
    fields = {":message-type": message_type, ":content-type": "application/json"}
    fields[":event-type" if message_type == "event" else ":exception-type"] = event_type
    headers = b""
    for key, value in fields.items():
        name = key.encode()
        value = value.encode()
        headers += bytes([len(name)]) + name + b"\x07" + struct.pack(">H", len(value)) + value
    payload = json.dumps(data).encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(payload), len(headers))
    frame = prelude + struct.pack(">I", zlib.crc32(prelude)) + headers + payload
    return frame + struct.pack(">I", zlib.crc32(frame))


@contextmanager
def _fake_server(*, stream_error=False, startup_error=False):
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            if startup_error:
                body = json.dumps({"message": "Synthetic denied"}).encode()
                self.send_response(403)
                self.send_header("x-amzn-errortype", "AccessDeniedException")
                self.send_header("Content-Type", "application/json")
            elif self.path.endswith("/converse-stream"):
                selected = EVENTS[:2] if stream_error else EVENTS
                body = b"".join(_wire_event(name, data) for event in selected for name, data in event.items())
                if stream_error:
                    body += _wire_event(
                        "internalServerException", {"message": "Synthetic stream failure"}, message_type="exception"
                    )
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.amazon.eventstream")
            else:
                body = json.dumps(RESPONSE).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("x-amzn-requestid", "synthetic-request")
            self.send_header("Set-Cookie", "session=synthetic-private-header")
            self.send_header("Authorization", "synthetic-private-header")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _client_kwargs(endpoint):
    return dict(
        region_name="us-east-1",
        aws_access_key_id="synthetic-access-key",
        aws_secret_access_key="synthetic-secret-key",
        aws_session_token="synthetic-session-token",
        endpoint_url=endpoint,
        config=Config(retries={"max_attempts": 0}, proxies={}),
    )


def _init(**kwargs):
    agentreplay.init(api_key="synthetic-agentreplay", **kwargs)


def _recorded():
    records = [s.to_dict() for s in agentreplay.get_recorded_spans() if s.type == "llm"]
    agentreplay.shutdown()
    unpatch_all()
    # Exercise the actual serialized representation, not an in-memory shortcut.
    return json.loads(json.dumps(records))


def _safe_response(response):
    result = copy.deepcopy(response)
    result["ResponseMetadata"]["HTTPHeaders"] = {}
    return result


def _no_http_sync(self, *args, **kwargs):
    raise AssertionError("Replay attempted the real boto3 API call")


async def _no_http_async(self, *args, **kwargs):
    raise AssertionError("Replay attempted the real aiobotocore API call")


def test_sync_converse_and_lazy_stream_roundtrip(monkeypatch):
    with _fake_server() as (endpoint, requests):
        # Verify existing clients get patched too.
        client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs(endpoint))
        _init()
        response = client.converse(**REQUEST)
        stream_response = client.converse_stream(**REQUEST)
        assert len(agentreplay.get_recorded_spans()) == 1
        iterator = iter(stream_response["stream"])
        first = next(iterator)
        assert first == EVENTS[0]
        first["messageStart"]["role"] = "mutated"
        assert list(iterator) == EVENTS[1:]
        stream_response["stream"].close()
        client.close()
    assert [path for path, _ in requests] == ["/model/test-model/converse", "/model/test-model/converse-stream"]
    assert requests[0][1] == requests[1][1] == {"messages": REQUEST["messages"]}
    records = _recorded()
    assert len(records) == 2
    assert records[1]["output"]["chunks"] == EVENTS
    assert records[1]["output"]["complete"] is True
    assert records[0]["input"] == REQUEST
    assert "synthetic-secret-key" not in json.dumps(records)
    assert "synthetic-private-header" not in json.dumps(records)
    assert response["ResponseMetadata"]["HTTPHeaders"]["authorization"] == "synthetic-private-header"

    monkeypatch.setattr(BaseClient, "_make_api_call", _no_http_sync)
    with replay_mode(records, strict_matching=True) as replay:
        with pytest.raises(ReplayDivergence):
            client.converse(**dict(REQUEST, modelId="different"))
        assert client.converse(**REQUEST) == _safe_response(response)
        output = client.converse_stream(**REQUEST)
        assert output["ResponseMetadata"] == _safe_response({"ResponseMetadata": stream_response["ResponseMetadata"]})["ResponseMetadata"]
        assert list(output["stream"]) == EVENTS
        assert list(output["stream"]) == []
        output["stream"].close()
        assert replay.remaining_count() == 0
    assert BaseClient._make_api_call is _no_http_sync


@pytest.mark.asyncio
async def test_async_converse_and_lazy_stream_roundtrip(monkeypatch):
    with _fake_server() as (endpoint, requests):
        _init()
        session = aiobotocore_session.get_session()
        async with session.create_client("bedrock-runtime", **_client_kwargs(endpoint)) as client:
            response = await client.converse(**REQUEST)
            streaming = await client.converse_stream(**REQUEST)
            assert len(agentreplay.get_recorded_spans()) == 1
            events = [event async for event in streaming["stream"]]
            assert events == EVENTS
            streaming["stream"].close()
    assert len(requests) == 2
    records = _recorded()
    assert len(records) == 2
    monkeypatch.setattr(AioBaseClient, "_make_api_call", _no_http_async)
    async with session.create_client("bedrock-runtime", **_client_kwargs(endpoint)) as client:
        with replay_mode(records, strict_matching=True) as replay:
            assert await client.converse(**REQUEST) == _safe_response(response)
            stream = (await client.converse_stream(**REQUEST))["stream"]
            assert [event async for event in stream] == EVENTS
            stream.close()
            assert replay.remaining_count() == 0
        assert AioBaseClient._make_api_call is _no_http_async


@pytest.mark.parametrize("stream_error", [False, True])
def test_partial_or_failed_stream_never_silently_replays(monkeypatch, stream_error):
    with _fake_server(stream_error=stream_error) as (endpoint, _):
        _init()
        client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs(endpoint))
        stream = client.converse_stream(**REQUEST)["stream"]
        iterator = iter(stream)
        assert next(iterator) == EVENTS[0]
        if stream_error:
            assert next(iterator) == EVENTS[1]
            with pytest.raises(Exception, match="Synthetic stream failure"):
                next(iterator)
        stream.close()
    records = _recorded()
    assert len(records) == 1
    assert records[0]["output"]["complete"] is False
    monkeypatch.setattr(BaseClient, "_make_api_call", _no_http_sync)
    with replay_mode(records, strict_matching=True):
        if stream_error:
            replayed = iter(client.converse_stream(**REQUEST)["stream"])
            assert next(replayed) == EVENTS[0]
            assert next(replayed) == EVENTS[1]
            with pytest.raises(ReplayedError, match="EventStreamError"):
                next(replayed)
        else:
            with pytest.raises(ReplayError, match="incomplete"):
                client.converse_stream(**REQUEST)


def test_startup_error_unsupported_call_and_different_service(monkeypatch):
    with _fake_server(startup_error=True) as (endpoint, _):
        client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs(endpoint))
        _init()
        with pytest.raises(Exception, match="Synthetic denied"):
            client.converse_stream(**REQUEST)
    records = _recorded()
    assert records[0]["output"] is None
    assert "Synthetic denied" not in json.dumps(records)
    assert records[0]["error"]["status"] == 403
    s3 = boto3.session.Session().client("s3", **_client_kwargs(endpoint))
    result = {"sentinel": True}
    monkeypatch.setattr(BaseClient, "_make_api_call", lambda self, operation_name, api_params: result)
    with replay_mode(records, strict_matching=True):
        with pytest.raises(ReplayedError, match="AccessDeniedException"):
            client.converse_stream(**REQUEST)
        with pytest.raises(ReplayError, match="unsupported Bedrock Runtime"):
            client.invoke_model(modelId="test-model", body=b"{}")
        assert s3.list_buckets() is result


def test_binary_request_and_event_roundtrip(monkeypatch):
    # Real generated Runtime method and native event dict contract, with a
    # fake transport seam for arbitrary proprietary model payload bytes.
    raw_events = [{"chunk": {"bytes": b"\x00\xffsynthetic"}}]
    raw = type("FakeEventStream", (), {"__iter__": lambda self: iter(raw_events), "close": lambda self: None})()
    monkeypatch.setattr(BaseClient, "_make_api_call", lambda self, name, params: {"body": raw})
    client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs("http://127.0.0.1:9"))
    _init()
    prompt = {"modelId": "test-model", "body": b"\x01\xff"}
    assert list(client.invoke_model_with_response_stream(**prompt)["body"]) == raw_events
    records = _recorded()
    monkeypatch.setattr(BaseClient, "_make_api_call", _no_http_sync)
    with replay_mode(records, strict_matching=True):
        with pytest.raises(ReplayDivergence):
            client.invoke_model_with_response_stream(modelId="test-model", body=b"\x01\x00")
        assert list(client.invoke_model_with_response_stream(**prompt)["body"]) == raw_events


def test_disabled_unpatch_and_nonruntime_recording_passthrough(monkeypatch):
    result = {"sentinel": True}
    original = lambda self, name, params: result
    monkeypatch.setattr(BaseClient, "_make_api_call", original)
    runtime = boto3.session.Session().client("bedrock-runtime", **_client_kwargs("http://127.0.0.1:9"))
    other = boto3.session.Session().client("s3", **_client_kwargs("http://127.0.0.1:9"))
    _init(enabled=False)
    assert patch_bedrock()
    wrapped = BaseClient._make_api_call
    assert patch_bedrock()
    assert BaseClient._make_api_call is wrapped
    assert runtime.converse(**REQUEST) is result
    assert other.list_buckets() is result
    assert not agentreplay.get_recorded_spans()
    unpatch_bedrock()
    assert BaseClient._make_api_call is original


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_error", [False, True])
async def test_async_partial_and_failure(monkeypatch, stream_error):
    session = aiobotocore_session.get_session()
    with _fake_server(stream_error=stream_error) as (endpoint, _):
        _init()
        async with session.create_client("bedrock-runtime", **_client_kwargs(endpoint)) as client:
            stream = (await client.converse_stream(**REQUEST))["stream"]
            iterator = stream.__aiter__()
            assert await iterator.__anext__() == EVENTS[0]
            if stream_error:
                assert await iterator.__anext__() == EVENTS[1]
                with pytest.raises(Exception, match="Synthetic stream failure"):
                    await iterator.__anext__()
            stream.close()
    records = _recorded()
    assert records[0]["output"]["complete"] is False
    monkeypatch.setattr(AioBaseClient, "_make_api_call", _no_http_async)
    async with session.create_client("bedrock-runtime", **_client_kwargs(endpoint)) as client:
        with replay_mode(records, strict_matching=True):
            if stream_error:
                iterator = (await client.converse_stream(**REQUEST))["stream"].__aiter__()
                assert await iterator.__anext__() == EVENTS[0]
                assert await iterator.__anext__() == EVENTS[1]
                with pytest.raises(ReplayedError, match="EventStreamError"):
                    await iterator.__anext__()
            else:
                with pytest.raises(ReplayError, match="incomplete"):
                    await client.converse_stream(**REQUEST)


def test_deferred_stream_retains_origin_and_redacts(monkeypatch):
    def redact(data):
        if "messages" in data:
            return dict(data, messages=[{"redacted": True}])
        if data.get("streaming"):
            return dict(data, chunks=[{"redacted": True} for chunk in data["chunks"]])
        return data

    with _fake_server() as (endpoint, _):
        _init(redact=redact)
        client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs(endpoint))
        run = _state.get_run_id()
        _state.push_parent_span_id("original-parent")
        body = client.converse_stream(**REQUEST)["stream"]
        _state.pop_parent_span_id("original-parent")
        _state.push_parent_span_id("unrelated-parent")
        try:
            assert list(body) == EVENTS
        finally:
            _state.pop_parent_span_id("unrelated-parent")
            body.close()
    records = _recorded()
    assert records[0]["run_id"] == run
    assert records[0]["parent_id"] == "original-parent"
    assert records[0]["input"]["messages"] == [{"redacted": True}]
    assert records[0]["output"]["chunks"] == [{"redacted": True}] * len(EVENTS)
    monkeypatch.setattr(BaseClient, "_make_api_call", _no_http_sync)
    with replay_mode(records, strict_matching=True):
        assert list(client.converse_stream(**REQUEST)["stream"]) == [{"redacted": True}] * len(EVENTS)


def test_doctor_reports_installed_bedrock_sdks():
    from agentreplay.doctor import detect_frameworks
    assert {"AWS Bedrock (boto3)", "AWS Bedrock (aiobotocore)"} <= {
        check.name for check in detect_frameworks()
    }


@pytest.mark.parametrize("limit", ["chunks", "bytes"])
def test_oversized_stream_is_marked_incomplete_without_truncating_live_result(monkeypatch, limit):
    from agentreplay.patching import bedrock_patch
    if limit == "chunks":
        monkeypatch.setattr(bedrock_patch, "MAX_CAPTURE_CHUNKS", 2)
    else:
        monkeypatch.setattr(bedrock_patch, "MAX_SPAN_BYTES", 2049)
    with _fake_server() as (endpoint, _):
        _init()
        client = boto3.session.Session().client("bedrock-runtime", **_client_kwargs(endpoint))
        assert list(client.converse_stream(**REQUEST)["stream"]) == EVENTS
    records = _recorded()
    assert not records[0]["output"]["complete"]
    assert records[0]["output"]["capture_failed"]
    monkeypatch.setattr(BaseClient, "_make_api_call", _no_http_sync)
    with replay_mode(records, strict_matching=True):
        with pytest.raises(ReplayError, match="incomplete"):
            client.converse_stream(**REQUEST)


@pytest.mark.asyncio
async def test_async_cancellation_marks_stream_incomplete_and_does_not_swallow_cancel(monkeypatch):
    class CancelledEvents:
        async def __aiter__(self):
            yield EVENTS[0]
            raise asyncio.CancelledError()
        def close(self):
            pass

    async def fake(self, name, params):
        return {"stream": CancelledEvents()}

    monkeypatch.setattr(AioBaseClient, "_make_api_call", fake)
    session = aiobotocore_session.get_session()
    _init()
    async with session.create_client("bedrock-runtime", **_client_kwargs("http://127.0.0.1:9")) as client:
        stream = (await client.converse_stream(**REQUEST))["stream"]
        iterator = stream.__aiter__()
        assert await iterator.__anext__() == EVENTS[0]
        with pytest.raises(asyncio.CancelledError):
            await iterator.__anext__()
        stream.close()
    records = _recorded()
    assert not records[0]["output"]["complete"]
    assert records[0]["output"]["chunks"] == EVENTS[:1]
    monkeypatch.setattr(AioBaseClient, "_make_api_call", _no_http_async)
    async with session.create_client("bedrock-runtime", **_client_kwargs("http://127.0.0.1:9")) as client:
        with replay_mode(records, strict_matching=True):
            with pytest.raises(ReplayError, match="incomplete"):
                await client.converse_stream(**REQUEST)
