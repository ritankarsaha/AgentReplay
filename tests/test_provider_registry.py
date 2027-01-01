"""Cross-provider integration: real SDK entrypoints, synthetic local traffic only."""
from __future__ import annotations

import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest

import agentreplay
from agentreplay import patching
from agentreplay.patching import bedrock_patch
from agentreplay.replay import ReplayDivergence, ReplayError, replay_mode


def test_all_native_providers_record_and_replay_in_one_run(monkeypatch):
    google = pytest.importorskip("google.genai")
    mistral = pytest.importorskip("mistralai.client")
    boto3 = pytest.importorskip("boto3")
    from botocore.config import Config
    from google.genai import models
    from mistralai.client.chat import Chat
    from botocore.client import BaseClient

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    calls = []
    service = {"allow": True}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            if not service["allow"]:
                self.send_error(403)
                return
            if self.path.endswith(":generateContent"):
                result = {"candidates": [{"content": {"role": "model",
                           "parts": [{"text": "google-synthetic"}]}}]}
            elif self.path.endswith("/chat/completions"):
                result = {"id": "synthetic", "object": "chat.completion", "created": 1,
                          "model": "mistral-test", "choices": [{"index": 0,
                          "message": {"role": "assistant", "content": "mistral-synthetic"},
                          "finish_reason": "stop"}], "usage": {"prompt_tokens": 1,
                          "completion_tokens": 1, "total_tokens": 2}}
            elif self.path.endswith("/converse"):
                result = {"output": {"message": {"role": "assistant",
                          "content": [{"text": "bedrock-synthetic"}]}},
                          "stopReason": "end_turn", "usage": {"inputTokens": 1,
                          "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 3}}
            else:
                self.send_error(404)
                return
            content = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    targets = [(models.Models, "generate_content"), (Chat, "complete"),
               (BaseClient, "_make_api_call")]
    original = [getattr(cls, name) for cls, name in targets]
    g = google.Client(api_key="synthetic-only", vertexai=False,
                      http_options={"base_url": endpoint, "api_version": "v1beta"})
    b = boto3.client("bedrock-runtime", endpoint_url=endpoint,
                     region_name="us-east-1", aws_access_key_id="synthetic",
                     aws_secret_access_key="synthetic", config=Config(retries={"max_attempts": 0}, proxies={}))
    request = {"modelId": "bedrock-test",
               "messages": [{"role": "user", "content": [{"text": "same prompt"}]}]}
    try:
        with httpx.Client(trust_env=False) as transport:
            m = mistral.Mistral(api_key="synthetic-only", client=transport, server_url=endpoint)
            kwargs = {"model": "mistral-test", "messages": [{"role": "user", "content": "same prompt"}]}
            agentreplay.init(api_key="synthetic-only")
            recording = [getattr(cls, name) for cls, name in targets]
            assert all(a is not b for a,b in zip(recording, original))
            patching.patch_all()
            assert recording == [getattr(cls, name) for cls, name in targets]
            g_first = g.models.generate_content(model="gemini-test", contents="same prompt")
            m_first = m.chat.complete(**kwargs)
            b_first = b.converse(**request)
            spans = [s.to_dict() for s in agentreplay.get_recorded_spans()]
            assert len(spans) == 3 and len(calls) == 3
            assert len({s["run_id"] for s in spans}) == 1
            assert {s["name"] for s in spans} == {
                "google.genai.models.generate_content", "mistral.chat.complete", "bedrock-runtime.converse"
            }
            patching.unpatch_all()
            assert original == [getattr(cls, name) for cls, name in targets]
            service["allow"] = False
            with replay_mode(json.loads(json.dumps(spans)), strict_matching=True) as replay:
                with pytest.raises(ReplayDivergence):
                    g.models.generate_content(model="gemini-test", contents="changed prompt")
                assert b.converse(**request)["output"] == b_first["output"]
                assert m.chat.complete(**kwargs) == m_first
                assert g.models.generate_content(model="gemini-test", contents="same prompt").text == g_first.text
                assert replay.remaining_count() == 0
                with pytest.raises(ReplayDivergence):
                    m.chat.complete(**kwargs)
            assert original == [getattr(cls, name) for cls, name in targets]
            assert len(calls) == 3
    finally:
        agentreplay.shutdown()
        patching.unpatch_all()
        if hasattr(g, "close"):
            g.close()
        b.close()
        server.shutdown()
        server.server_close()
        thread.join()


def test_bedrock_normalizer_rejects_unstable_body_without_consuming():
    stream = io.BytesIO(b"synthetic input")
    with pytest.raises(TypeError):
        bedrock_patch.request_payload({"body": stream})
    assert stream.tell() == 0 and not stream.closed
    assert bedrock_patch.request_payload({"body": bytearray(b"sample")}) == bedrock_patch.request_payload({"body": b"sample"})
    with pytest.raises(TypeError):
        bedrock_patch.request_payload({"ambiguous": {"__agentreplay_type__": "bytes", "value": "Zm9v"}})
    with pytest.raises(TypeError):
        bedrock_patch.request_payload({"topP": float("nan")})


def test_bedrock_real_sdk_rejects_unsupported_body_in_replay(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    from botocore.config import Config
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    client = boto3.client("bedrock-runtime", endpoint_url="http://127.0.0.1:1",
                          region_name="us-east-1", aws_access_key_id="synthetic",
                          aws_secret_access_key="synthetic", config=Config(retries={"max_attempts": 0}, proxies={}))
    body = io.BytesIO(b"synthetic only")
    try:
        with replay_mode([], strict_matching=True):
            with pytest.raises(ReplayError, match="normalize Bedrock"):
                client.invoke_model_with_response_stream(modelId="test", body=body)
        assert body.tell() == 0
    finally:
        client.close()


@pytest.mark.parametrize("provider", ["genai", "mistral", "bedrock"])
@pytest.mark.parametrize("complete,error", [(True, {"type": "synthetic"}), (None, {"type": "synthetic"}), (False, None)])
def test_malformed_stream_envelope_fails_closed(provider, complete, error):
    from agentreplay.replay import genai, mistral, bedrock
    call = SimpleNamespace(output={"streaming": True, "chunks": [{}], "complete": complete,
                                 "response": {}, "capture_failed": False}, error=error)
    with pytest.raises(ReplayError):
        if provider == "genai":
            genai._chunks(call)
        elif provider == "mistral":
            mistral._restore(call, streaming=True, is_async=False)
        else:
            bedrock._response(None, lambda *args: call, "ConverseStream", {}, False)


def test_doctor_reports_unsupported_provider_major_versions(monkeypatch):
    from importlib import metadata
    from agentreplay.doctor import detect_frameworks
    version = {"google-genai": "2.0", "mistralai": "1.0", "boto3": "1.44", "aiobotocore": "3.11"}
    def lookup(dist):
        if dist not in version:
            raise metadata.PackageNotFoundError(dist)
        return version[dist]
    monkeypatch.setattr(metadata, "version", lookup)
    checks = {c.name: c for c in detect_frameworks()}
    assert not checks["Google GenAI SDK"].ok
    assert not checks["Mistral SDK"].ok
    assert checks["AWS Bedrock (boto3)"].ok
    assert checks["AWS Bedrock (aiobotocore)"].ok
