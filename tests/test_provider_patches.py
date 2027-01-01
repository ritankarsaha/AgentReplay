"""Offline contract tests for Google GenAI / Bedrock / Mistral / Cohere patches.

No provider SDKs or network calls: each test installs a tiny fake module at
the real SDK import path, records through it, and strict-replays offline.
"""

import asyncio
import sys
import types

import pytest

import agentreplay
from agentreplay.patching import (
    bedrock_patch,
    cohere_patch,
    google_genai_patch,
    mistral_patch,
    unpatch_all,
)
from agentreplay.replay import ReplayDivergence, replay_mode


class FakeResponse:
    def __init__(self, **data):
        self._data = data

    def model_dump(self):
        return dict(self._data)


def _module(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_google_genai_sync_async_streaming_and_strict_replay(monkeypatch):
    calls = []

    class Models:
        def generate_content(self, **kwargs):
            calls.append(("sync", kwargs))
            return FakeResponse(text="hello", model=kwargs.get("model"))

        def generate_content_stream(self, **kwargs):
            calls.append(("stream", kwargs))
            return iter([FakeResponse(text="chunk")])

    class AsyncModels:
        async def generate_content(self, **kwargs):
            calls.append(("async", kwargs))
            return FakeResponse(text="async hello", model=kwargs.get("model"))

        async def generate_content_stream(self, **kwargs):
            calls.append(("async-stream", kwargs))

            async def _gen():
                yield FakeResponse(text="chunk")

            return _gen()

    _module(monkeypatch, "google.genai", Models=Models, AsyncModels=AsyncModels)
    _module(monkeypatch, "google.genai.models", Models=Models, AsyncModels=AsyncModels)

    agentreplay.init(api_key="key", project_id="proj")
    models = Models()
    response = models.generate_content(model="gemini-2.0-flash", contents="hi")
    assert response.model_dump()["text"] == "hello"

    async_response = asyncio.run(
        AsyncModels().generate_content(model="gemini-2.0-flash", contents="hi async")
    )
    assert async_response.model_dump()["text"] == "async hello"

    stream = models.generate_content_stream(model="gemini-2.0-flash", contents="hi stream")
    assert next(iter(stream)).model_dump()["text"] == "chunk"

    spans = agentreplay.get_recorded_spans()
    assert [span.name for span in spans] == [
        "google.genai.models.generate_content",
        "google.genai.models.generate_content",
        "google.genai.models.generate_content_stream",
    ]
    assert spans[0].input == {"model": "gemini-2.0-flash", "contents": "hi"}
    assert spans[0].output == {"text": "hello", "model": "gemini-2.0-flash"}
    assert spans[2].output == {"streaming": True}

    unpatch_all()
    recorded = list(spans)
    before = len(calls)
    with replay_mode(recorded, strict_matching=True):
        replayed = Models().generate_content(model="gemini-2.0-flash", contents="hi")
    assert replayed == {"text": "hello", "model": "gemini-2.0-flash"}
    assert len(calls) == before  # replay never touched the live SDK method

    with pytest.raises(ReplayDivergence):
        with replay_mode(recorded, strict_matching=True):
            Models().generate_content(model="gemini-2.0-flash", contents="different")


def test_mistral_sync_async_streaming_and_strict_replay(monkeypatch):
    calls = []

    class Chat:
        def complete(self, **kwargs):
            calls.append(("sync", kwargs))
            return FakeResponse(text="hello")

        async def complete_async(self, **kwargs):
            calls.append(("async", kwargs))
            return FakeResponse(text="async hello")

        def stream(self, **kwargs):
            calls.append(("stream", kwargs))
            return iter([FakeResponse(text="chunk")])

        async def stream_async(self, **kwargs):
            calls.append(("async-stream", kwargs))
            return iter([FakeResponse(text="chunk")])

    _module(monkeypatch, "mistralai")
    _module(monkeypatch, "mistralai.chat", Chat=Chat)

    agentreplay.init(api_key="key", project_id="proj")
    chat = Chat()
    assert chat.complete(model="mistral-small", messages=[]).model_dump()["text"] == "hello"
    assert asyncio.run(
        chat.complete_async(model="mistral-small", messages=[])
    ).model_dump()["text"] == "async hello"
    assert next(iter(chat.stream(model="mistral-small", messages=[]))).model_dump()["text"] == "chunk"

    spans = agentreplay.get_recorded_spans()
    assert [span.name for span in spans] == [
        "mistralai.chat.complete",
        "mistralai.chat.complete",
        "mistralai.chat.stream",
    ]
    assert spans[2].output == {"streaming": True}

    unpatch_all()
    before = len(calls)
    with replay_mode(list(spans), strict_matching=True):
        replayed = Chat().complete(model="mistral-small", messages=[])
    assert replayed == {"text": "hello"}
    assert len(calls) == before


def test_cohere_sync_async_streaming_and_strict_replay(monkeypatch):
    calls = []

    class Client:
        def chat(self, **kwargs):
            calls.append(("sync", kwargs))
            return FakeResponse(text="hello")

        def chat_stream(self, **kwargs):
            calls.append(("stream", kwargs))
            return iter([FakeResponse(text="chunk")])

    class AsyncClient:
        async def chat(self, **kwargs):
            calls.append(("async", kwargs))
            return FakeResponse(text="async hello")

    _module(monkeypatch, "cohere")
    _module(monkeypatch, "cohere.client", Client=Client, AsyncClient=AsyncClient)
    monkeypatch.setitem(sys.modules, "cohere.client_v2", None)

    agentreplay.init(api_key="key", project_id="proj")
    assert Client().chat(message="hi").model_dump()["text"] == "hello"
    assert asyncio.run(AsyncClient().chat(message="hi")).model_dump()["text"] == "async hello"
    assert next(iter(Client().chat_stream(message="hi"))).model_dump()["text"] == "chunk"

    spans = agentreplay.get_recorded_spans()
    assert [span.name for span in spans] == ["cohere.chat", "cohere.chat", "cohere.chat_stream"]
    assert spans[2].output == {"streaming": True}

    unpatch_all()
    before = len(calls)
    with replay_mode(list(spans), strict_matching=True):
        replayed = Client().chat(message="hi")
    assert replayed == {"text": "hello"}
    assert len(calls) == before


def test_bedrock_invoke_converse_and_strict_replay(monkeypatch):
    calls = []

    class BaseClient:
        def __init__(self, service_name):
            self.meta = types.SimpleNamespace(
                service_model=types.SimpleNamespace(service_name=service_name)
            )

        def _make_api_call(self, operation_name, api_params):
            calls.append((operation_name, api_params))
            if operation_name == "Converse":
                return {"output": {"message": {"content": [{"text": "converse hello"}]}}}
            return {"body": b'{"outputText": "hello"}', "contentType": "application/json"}

    _module(monkeypatch, "botocore")
    _module(monkeypatch, "botocore.client", BaseClient=BaseClient)
    monkeypatch.setitem(sys.modules, "aiobotocore.client", None)

    agentreplay.init(api_key="key", project_id="proj")
    bedrock = BaseClient("bedrock-runtime")
    result = bedrock._make_api_call(
        "InvokeModel",
        {"modelId": "anthropic.claude", "body": b'{"prompt": "hi"}'},
    )
    assert result["body"] == b'{"outputText": "hello"}'
    bedrock._make_api_call(
        "Converse",
        {"modelId": "anthropic.claude", "messages": [{"role": "user", "content": "hi"}]},
    )
    # Non-bedrock services and unrelated operations pass through unrecorded.
    BaseClient("s3")._make_api_call("GetObject", {"Bucket": "b"})
    bedrock._make_api_call("ListFoundationModels", {})

    spans = agentreplay.get_recorded_spans()
    assert [span.name for span in spans] == ["bedrock.invoke_model", "bedrock.converse"]
    assert spans[0].input["body"] == {"prompt": "hi"}
    assert spans[0].output["body"] == {"outputText": "hello"}
    assert spans[1].output["output"]["message"]["content"][0]["text"] == "converse hello"

    unpatch_all()
    before = len(calls)
    with replay_mode(list(spans), strict_matching=True):
        replayed = BaseClient("bedrock-runtime")._make_api_call(
            "InvokeModel",
            {"modelId": "anthropic.claude", "body": b'{"prompt": "hi"}'},
        )
    assert replayed["body"] == {"outputText": "hello"}
    assert len(calls) == before  # strict replay never called the live dispatcher


def test_bedrock_boto3_factory_fallback_records_and_replays(monkeypatch):
    calls = []

    class FakeClient:
        def invoke_model(self, **kwargs):
            calls.append(kwargs)
            return {"body": b'{"outputText": "factory hello"}'}

    fake_boto3 = _module(monkeypatch, "boto3")
    fake_boto3.client = lambda *args, **kwargs: FakeClient()
    monkeypatch.setitem(sys.modules, "botocore.client", None)
    monkeypatch.setitem(sys.modules, "aiobotocore.client", None)

    agentreplay.init(api_key="key", project_id="proj")
    client = fake_boto3.client("bedrock-runtime")
    assert client.invoke_model(modelId="m", body=b'{"prompt": "hi"}')["body"]

    spans = agentreplay.get_recorded_spans()
    assert [span.name for span in spans] == ["bedrock.invoke_model"]
    assert spans[0].output["body"] == {"outputText": "factory hello"}

    unpatch_all()
    before = len(calls)
    with replay_mode(list(spans), strict_matching=True):
        replayed = fake_boto3.client("bedrock-runtime").invoke_model(
            modelId="m", body=b'{"prompt": "hi"}'
        )
    assert replayed["body"] == {"outputText": "factory hello"}
    assert len(calls) == before


def test_missing_provider_packages_are_noops(monkeypatch):
    for name in ("google.genai.models", "google.genai", "mistralai.chat", "mistralai", "cohere"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in ("botocore.client", "aiobotocore.client"):
        monkeypatch.setitem(sys.modules, name, None)

    google_genai_patch.unpatch_google_genai()
    bedrock_patch.unpatch_bedrock()
    mistral_patch.unpatch_mistral()
    cohere_patch.unpatch_cohere()

    assert google_genai_patch.patch_google_genai() is False
    assert bedrock_patch.patch_bedrock() is False
    assert mistral_patch.patch_mistral() is False
    assert cohere_patch.patch_cohere() is False
