"""Offline contract with the real optional google-genai SDK and synthetic HTTP."""
from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

import agentreplay
from agentreplay import _state, patching
from agentreplay.patching import genai_patch
from agentreplay.replay import replay_mode
from agentreplay.replay.exceptions import ReplayDivergence, ReplayError, ReplayedError

genai = pytest.importorskip("google.genai")
from google.genai import types  # noqa: E402

MODEL = "gemini-test"


def response(text):
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1, "totalTokenCount": 5},
    }


@pytest.fixture
def server(monkeypatch):
    # Ensure the synthetic loopback request cannot be routed through a proxy.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    calls = []
    settings = {"fail": False, "midstream_error": False, "inline_data": False, "numbered": False, "pause": None}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            calls.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            if settings["fail"]:
                body = json.dumps({"error": {"code": 400, "message": "synthetic failure", "status": "INVALID_ARGUMENT", "details": [{"secret": "synthetic-credential-like-value"}]}}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
            elif ":streamGenerateContent" in self.path:
                texts = ("alpha", "beta")
                if settings["numbered"]:
                    texts = tuple(f"{len(calls)}-{t}" for t in texts)
                body = "".join(f"data: {json.dumps(response(t))}\n\n" for t in texts).encode()
                if settings["midstream_error"]:
                    body = f"data: {json.dumps(response('alpha'))}\n\ndata: invalid-json\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
            else:
                value = response("synthetic answer")
                if settings["inline_data"]:
                    value["candidates"][0]["content"]["parts"] = [
                        {"inlineData": {"data": "/wE=", "mimeType": "image/png"}}
                    ]
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if settings["pause"] is not None and ":streamGenerateContent" in self.path:
                boundary = body.index(b"\n\n") + 2
                self.wfile.write(body[:boundary])
                self.wfile.flush()
                settings["pause_wait_expired"] = not settings["pause"].wait(5)
                try:
                    self.wfile.write(body[boundary:])
                except BrokenPipeError:
                    pass
            else:
                self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=srv.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", calls, settings
    finally:
        srv.shutdown()
        srv.server_close()
        worker.join()


def client(server):
    return genai.Client(
        api_key="synthetic-test-only", vertexai=False,
        http_options=types.HttpOptions(base_url=server[0], api_version="v1beta"),
    )


def init(**kwargs):
    agentreplay.init(api_key="synthetic", project_id="test", **kwargs)


def test_real_sync_record_and_strict_replay(server):
    c = client(server)
    init()
    try:
        config = types.GenerateContentConfig(temperature=.4)
        assert c.models.generate_content(model=MODEL, contents="hello", config=config).text == "synthetic answer"
        spans = [s.to_dict() for s in agentreplay.get_recorded_spans()]
        assert len(spans) == 1
        span = spans[0]
        assert span["name"] == "google.genai.models.generate_content"
        assert span["input"]["config"] == {"temperature": .4}
        assert json.loads(json.dumps(span)) == span
        assert len(server[1]) == 1
        with replay_mode(spans, strict_matching=True) as session:
            result = c.models.generate_content(model=MODEL, contents="hello", config={"temperature": .4})
            assert isinstance(result, types.GenerateContentResponse)
            assert result.text == "synthetic answer"
            assert session.remaining_count() == 0
            with pytest.raises(ReplayDivergence):
                c.models.generate_content(model=MODEL, contents="hello", config={"temperature": .5})
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


async def test_real_async_record_and_stream_replay(server):
    c = client(server)
    init()
    try:
        result = await c.aio.models.generate_content(model=MODEL, contents="one")
        assert result.text == "synthetic answer"
        stream = await c.aio.models.generate_content_stream(model=MODEL, contents="two")
        assert [chunk.text async for chunk in stream] == ["alpha", "beta"]
        spans = [s.to_dict() for s in agentreplay.get_recorded_spans()]
        assert len(spans) == 2
        assert spans[1]["name"] == "google.genai.models.generate_content_stream"
        assert spans[1]["output"]["complete"] is True
        assert len(spans[1]["output"]["chunks"]) == 2
        with replay_mode(spans, strict_matching=True) as session:
            result = await c.aio.models.generate_content(model=MODEL, contents="one")
            assert result.text == "synthetic answer"
            stream = await c.aio.models.generate_content_stream(model=MODEL, contents="two")
            chunks = [chunk async for chunk in stream]
            assert all(isinstance(ch, types.GenerateContentResponse) for ch in chunks)
            assert [ch.text for ch in chunks] == ["alpha", "beta"]
            assert session.remaining_count() == 0
        assert len(server[1]) == 2
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


def test_real_sync_stream_records_lazily_and_replays(server):
    c = client(server)
    init()
    try:
        stream = c.models.generate_content_stream(model=MODEL, contents="stream")
        assert not agentreplay.get_recorded_spans()
        assert next(stream).text == "alpha"
        assert not agentreplay.get_recorded_spans()
        assert [ch.text for ch in stream] == ["beta"]
        spans = agentreplay.get_recorded_spans()
        assert len(spans) == 1
        with replay_mode(spans, strict_matching=True) as session:
            assert [ch.text for ch in c.models.generate_content_stream(model=MODEL, contents="stream")] == ["alpha", "beta"]
            assert session.remaining_count() == 0
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


def test_partial_stream_is_never_replayed_as_complete(server):
    c = client(server)
    init()
    try:
        stream = c.models.generate_content_stream(model=MODEL, contents="partial")
        assert next(stream).text == "alpha"
        stream.close()
        span, = agentreplay.get_recorded_spans()
        assert span.output["complete"] is False
        assert len(span.output["chunks"]) == 1
        assert span.error is None
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayError, match="incomplete"):
                list(c.models.generate_content_stream(model=MODEL, contents="partial"))
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


async def test_async_partial_stream_is_never_replayed_as_complete(server):
    c = client(server)
    init()
    try:
        stream = await c.aio.models.generate_content_stream(model=MODEL, contents="partial")
        assert (await stream.__anext__()).text == "alpha"
        await stream.aclose()
        span, = agentreplay.get_recorded_spans()
        assert span.output["complete"] is False
        assert len(span.output["chunks"]) == 1
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayError, match="incomplete"):
                await c.aio.models.generate_content_stream(model=MODEL, contents="partial")
        assert len(server[1]) == 1
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


def test_real_provider_error_records_and_replays_without_network(server):
    c = client(server)
    init()
    server[2]["fail"] = True
    try:
        with pytest.raises(Exception, match="synthetic failure"):
            c.models.generate_content(model=MODEL, contents="fail")
        span, = agentreplay.get_recorded_spans()
        assert span.output is None
        assert span.error["code"] == 400
        assert span.error["status"] == "INVALID_ARGUMENT"
        assert "synthetic failure" not in json.dumps(span.to_dict())
        assert "synthetic-credential-like-value" not in json.dumps(span.to_dict())
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayedError, match="HTTP 400"):
                c.models.generate_content(model=MODEL, contents="fail")
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


@pytest.mark.parametrize("is_async", [False, True])
async def test_real_stream_mid_iteration_error_replays_observed_prefix(server, is_async):
    c = client(server)
    init()
    server[2]["midstream_error"] = True
    try:
        if is_async:
            stream = await c.aio.models.generate_content_stream(model=MODEL, contents="fail")
            assert (await stream.__anext__()).text == "alpha"
            with pytest.raises(Exception):
                await stream.__anext__()
        else:
            stream = c.models.generate_content_stream(model=MODEL, contents="fail")
            assert next(stream).text == "alpha"
            with pytest.raises(Exception):
                next(stream)
        span, = agentreplay.get_recorded_spans()
        assert span.error is not None
        assert span.output["complete"] is False
        assert len(span.output["chunks"]) == 1
        with replay_mode([span], strict_matching=True):
            if is_async:
                stream = await c.aio.models.generate_content_stream(model=MODEL, contents="fail")
                assert (await stream.__anext__()).text == "alpha"
                with pytest.raises(ReplayedError):
                    await stream.__anext__()
            else:
                stream = c.models.generate_content_stream(model=MODEL, contents="fail")
                assert next(stream).text == "alpha"
                with pytest.raises(ReplayedError):
                    next(stream)
        assert len(server[1]) == 1
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


def test_json_roundtrip_preserves_inline_bytes_and_redaction(server):
    c = client(server)
    server[2]["inline_data"] = True
    seen = []

    def redact(payload):
        seen.append(payload)
        return json.loads(json.dumps(payload).replace("scratch prompt", "masked prompt"))

    init(redact=redact)
    try:
        part = types.Part.from_bytes(data=b"\xff\x01", mime_type="image/png")
        contents = [types.Part(text="scratch prompt"), part]
        config = types.GenerateContentConfig(
            temperature=.5,
            http_options=types.HttpOptions(headers={"x-synthetic-header": "transport-only-value"}),
        )
        result = c.models.generate_content(model=MODEL, contents=contents, config=config)
        assert result.candidates[0].content.parts[0].inline_data.data == b"\xff\x01"
        span, = agentreplay.get_recorded_spans()
        data = json.dumps(span.to_dict())
        assert "scratch prompt" not in data and "masked prompt" in data
        assert "transport-only-value" not in data and "sdk_http_response" not in data
        assert len(seen) == 2  # input and output; actual response unchanged
        with replay_mode([json.loads(data)], strict_matching=True):
            result = c.models.generate_content(
                model=MODEL, contents=contents, config={"temperature": .5},
            )
            assert result.candidates[0].content.parts[0].inline_data.data == b"\xff\x01"
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


def test_response_error_redaction_and_disabled_passthrough(server):
    c = client(server)
    init(enabled=False)
    try:
        assert c.models.generate_content(model=MODEL, contents="hi").text == "synthetic answer"
        assert agentreplay.get_recorded_spans() == []
        init(redact=lambda value: json.loads(json.dumps(value).replace("HTTP 400", "masked failure")))
        server[2]["fail"] = True
        with pytest.raises(Exception, match="synthetic failure"):
            c.models.generate_content(model=MODEL, contents="fail")
        span, = agentreplay.get_recorded_spans()
        assert "masked failure" in span.error["message"]
        assert "synthetic failure" not in json.dumps(span.to_dict())
    finally:
        if hasattr(c, "close"):
            c.close()


def test_delayed_stream_keeps_invocation_run_and_parent(server):
    c = client(server)
    init()
    try:
        run_id = agentreplay.get_run_id()
        _state.push_parent_span_id("original-parent")
        stream = c.models.generate_content_stream(model=MODEL, contents="context")
        _state.pop_parent_span_id("original-parent")
        _state.set_run_id("new-run")
        assert [ch.text for ch in stream] == ["alpha", "beta"]
        span, = agentreplay.get_recorded_spans()
        assert span.run_id == run_id and span.parent_id == "original-parent"
    finally:
        if hasattr(c, "close"):
            c.close()


def test_optional_adapter_patch_restoration_and_replay_init_guard(server, monkeypatch):
    from google.genai import models

    methods = [(getattr(models, cls), name) for cls, name, _, _ in genai_patch.TARGETS]
    originals = [getattr(cls, name) for cls, name in methods]
    c = client(server)
    init()
    try:
        wrappers = [getattr(cls, name) for cls, name in methods]
        assert all(a is not b for a, b in zip(originals, wrappers))
        assert genai_patch.patch_genai() is True
        assert wrappers == [getattr(cls, name) for cls, name in methods]
        c.models.generate_content(model=MODEL, contents="hi")
        spans = agentreplay.get_recorded_spans()
        with replay_mode(spans, strict_matching=True):
            replay_wrappers = [getattr(cls, name) for cls, name in methods]
            patching.patch_all()
            assert replay_wrappers == [getattr(cls, name) for cls, name in methods]
            assert c.models.generate_content(model=MODEL, contents="hi").text == "synthetic answer"
        assert len(server[1]) == 1
        assert wrappers == [getattr(cls, name) for cls, name in methods]
        genai_patch.unpatch_genai()
        assert originals == [getattr(cls, name) for cls, name in methods]
        # Explicitly simulate a host lacking the optional provider.
        import sys
        monkeypatch.setitem(sys.modules, "google.genai", None)
        assert genai_patch.patch_genai() is False
        with replay_mode([], strict_matching=True):
            pass
        assert originals == [getattr(cls, name) for cls, name in methods]
    finally:
        if hasattr(c, "close"):
            c.close()


def test_stream_strict_mismatch_does_not_fall_through(server):
    c = client(server)
    init()
    try:
        list(c.models.generate_content_stream(model=MODEL, contents="original"))
        spans = agentreplay.get_recorded_spans()
        with replay_mode(spans, strict_matching=True) as session:
            with pytest.raises(ReplayDivergence):
                list(c.models.generate_content_stream(model=MODEL, contents="changed"))
            assert session.remaining_count() == 1
            assert [ch.text for ch in c.models.generate_content_stream(model=MODEL, contents="original")] == ["alpha", "beta"]
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


def test_stream_capture_budget_does_not_interrupt_live_stream(server, monkeypatch):
    c = client(server)
    init()
    monkeypatch.setattr(genai_patch, "MAX_STREAM_CHUNKS", 1)
    try:
        assert [ch.text for ch in c.models.generate_content_stream(model=MODEL, contents="large")] == ["alpha", "beta"]
        span, = agentreplay.get_recorded_spans()
        assert span.output["complete"] is False
        assert span.output["truncated"] is True
        assert len(span.output["chunks"]) == 1
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayError, match="truncated"):
                list(c.models.generate_content_stream(model=MODEL, contents="large"))
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


def test_non_json_callable_requests_are_never_replayed_live(server):
    c = client(server)
    init()
    invoked = []

    def local_tool() -> str:
        """Local synthetic tool."""
        invoked.append(True)
        return "synthetic"

    config = types.GenerateContentConfig(tools=[local_tool])
    try:
        assert c.models.generate_content(model=MODEL, contents="hi", config=config).text == "synthetic answer"
        assert not agentreplay.get_recorded_spans()
        with replay_mode([], strict_matching=True):
            with pytest.raises(ReplayError, match="normalize"):
                c.models.generate_content(model=MODEL, contents="hi", config=config)
        assert len(server[1]) == 1
        assert not invoked
    finally:
        if hasattr(c, "close"):
            c.close()


def test_doctor_reports_optional_genai():
    from agentreplay.doctor import detect_frameworks

    assert any(check.name == "Google GenAI SDK" and check.ok for check in detect_frameworks())


def test_redaction_failure_never_breaks_host_application(server, capsys):
    c = client(server)

    def broken(_value):
        raise RuntimeError("synthetic redactor error")

    init(redact=broken)
    try:
        assert c.models.generate_content(model=MODEL, contents="hello").text == "synthetic answer"
        assert [ch.text for ch in c.models.generate_content_stream(model=MODEL, contents="hello")] == ["alpha", "beta"]
        assert not agentreplay.get_recorded_spans()
        assert "failed to record span" in capsys.readouterr().err
        assert len(server[1]) == 2
    finally:
        if hasattr(c, "close"):
            c.close()


@pytest.mark.parametrize("is_async", [False, True])
async def test_provider_stream_http_error_replays_without_network(server, is_async):
    c = client(server)
    init()
    server[2]["fail"] = True
    try:
        with pytest.raises(Exception, match="synthetic failure"):
            if is_async:
                stream = await c.aio.models.generate_content_stream(model=MODEL, contents="fail")
                await stream.__anext__()
            else:
                next(c.models.generate_content_stream(model=MODEL, contents="fail"))
        span, = agentreplay.get_recorded_spans()
        assert span.error is not None
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayedError, match="HTTP 400"):
                if is_async:
                    stream = await c.aio.models.generate_content_stream(model=MODEL, contents="fail")
                    await stream.__anext__()
                else:
                    next(c.models.generate_content_stream(model=MODEL, contents="fail"))
        assert len(server[1]) == 1
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


@pytest.mark.parametrize("is_async", [False, True])
async def test_identical_interleaved_streams_replay_the_correct_iterator(server, is_async):
    c = client(server)
    init()
    server[2]["numbered"] = True
    try:
        if is_async:
            a = await c.aio.models.generate_content_stream(model=MODEL, contents="same")
            b = await c.aio.models.generate_content_stream(model=MODEL, contents="same")
            assert (await b.__anext__()).text == "1-alpha"
            assert (await a.__anext__()).text == "2-alpha"
            assert [ch.text async for ch in b] == ["1-beta"]
            assert [ch.text async for ch in a] == ["2-beta"]
        else:
            a = c.models.generate_content_stream(model=MODEL, contents="same")
            b = c.models.generate_content_stream(model=MODEL, contents="same")
            assert next(b).text == "1-alpha"
            assert next(a).text == "2-alpha"
            assert [ch.text for ch in b] == ["1-beta"]
            assert [ch.text for ch in a] == ["2-beta"]
        spans = agentreplay.get_recorded_spans()
        assert len(spans) == 2
        assert spans[0].fingerprint == spans[1].fingerprint
        with replay_mode(spans, strict_matching=True):
            if is_async:
                a = await c.aio.models.generate_content_stream(model=MODEL, contents="same")
                b = await c.aio.models.generate_content_stream(model=MODEL, contents="same")
                assert [ch.text async for ch in b] == ["1-alpha", "1-beta"]
                assert [ch.text async for ch in a] == ["2-alpha", "2-beta"]
            else:
                a = c.models.generate_content_stream(model=MODEL, contents="same")
                b = c.models.generate_content_stream(model=MODEL, contents="same")
                assert [ch.text for ch in b] == ["1-alpha", "1-beta"]
                assert [ch.text for ch in a] == ["2-alpha", "2-beta"]
        assert len(server[1]) == 2
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


async def test_async_cancelled_iteration_records_only_observed_prefix(server):
    c = client(server)
    init()
    pause = Event()
    server[2]["pause"] = pause
    try:
        stream = await c.aio.models.generate_content_stream(model=MODEL, contents="cancel")
        assert (await stream.__anext__()).text == "alpha"
        # Early google-genai versions buffer the entire HTTP response before
        # yielding its first chunk. The adapter cannot manufacture a network
        # cancellation boundary that the underlying SDK does not expose.
        if server[2].get("pause_wait_expired"):
            await stream.aclose()
            pytest.skip("this SDK buffers the HTTP stream before first yield")
        pending = asyncio.create_task(stream.__anext__())
        await asyncio.sleep(.02)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        span, = agentreplay.get_recorded_spans()
        assert span.output["complete"] is False and len(span.output["chunks"]) == 1
        assert span.error is None
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayError, match="incomplete"):
                await c.aio.models.generate_content_stream(model=MODEL, contents="cancel")
        assert len(server[1]) == 1
    finally:
        pause.set()
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()


def test_extra_body_changes_fingerprint_without_recording_raw_transport(server):
    if "extra_body" not in types.HttpOptions.model_fields:
        pytest.skip("this google-genai version does not expose extra_body")
    c = client(server)
    init()
    try:
        config = types.GenerateContentConfig(
            http_options=types.HttpOptions(extra_body={"synthetic": {"Authorization": "synthetic-credential-like-value"}})
        )
        c.models.generate_content(model=MODEL, contents="extra", config=config)
        span, = agentreplay.get_recorded_spans()
        assert "synthetic-credential-like-value" not in json.dumps(span.to_dict())
        assert len(span.input["config"]["http_options"]["extra_body_fingerprint"]) == 64
        with replay_mode([span], strict_matching=True):
            changed = {"http_options": {"extra_body": {"synthetic": {"Authorization": "changed"}}}}
            with pytest.raises(ReplayDivergence):
                c.models.generate_content(model=MODEL, contents="extra", config=changed)
            assert c.models.generate_content(model=MODEL, contents="extra", config=config).text == "synthetic answer"
        assert len(server[1]) == 1
    finally:
        if hasattr(c, "close"):
            c.close()


async def test_cancelled_async_sdk_iterator_preserves_prefix_on_all_versions(server, monkeypatch):
    from google.genai import models

    # Older SDK HTTP transports buffer the body, so independently exercise
    # cancellation at the public SDK iterator boundary on every version.
    reached = asyncio.Event()
    pending_forever = asyncio.Event()
    closed = []

    async def controlled(self, **kwargs):
        async def chunks():
            try:
                yield types.GenerateContentResponse.model_validate(response("alpha"))
                reached.set()
                await pending_forever.wait()
            finally:
                closed.append(True)
        return chunks()

    monkeypatch.setattr(models.AsyncModels, "generate_content_stream", controlled)
    c = client(server)
    init()
    try:
        stream = await c.aio.models.generate_content_stream(model=MODEL, contents="controlled")
        assert (await stream.__anext__()).text == "alpha"
        task = asyncio.create_task(stream.__anext__())
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        span, = agentreplay.get_recorded_spans()
        assert len(span.output["chunks"]) == 1
        assert span.output["complete"] is False and span.error is None
        assert closed == [True]
        with replay_mode([span], strict_matching=True):
            with pytest.raises(ReplayError, match="incomplete"):
                await c.aio.models.generate_content_stream(model=MODEL, contents="controlled")
        assert not server[1]
    finally:
        if hasattr(c.aio, "aclose"):
            await c.aio.aclose()
        if hasattr(c, "close"):
            c.close()
