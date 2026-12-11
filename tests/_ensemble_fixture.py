from __future__ import annotations

import os
import time
from types import SimpleNamespace

import agentreplay


class ProviderUnavailableError(Exception):
    error_kind = "infrastructure"


@agentreplay.tool
def lookup(item: str) -> str:
    raise RuntimeError("real tool body must never run under mock_tools_mode")


def agent_by_model(payload):
    model = os.environ.get("AGENTREPLAY_MODEL", "model-a")
    lookup(payload["query"])
    if model == "model-b":
        return {"answer": "wrong", "model": model}
    if model == "model-timeout":
        raise TimeoutError("upstream timed out")
    if model == "model-unavailable":
        raise ProviderUnavailableError("provider offline")
    if model == "model-bad-agent":
        raise RuntimeError("agent logic crashed")
    return {"answer": "ok", "model": model}


def openai_agent(payload):
    import openai

    client = openai.OpenAI(api_key="test-key")
    resp = client.chat.completions.create(
        model="default-hardcoded-model",
        messages=[{"role": "user", "content": payload["query"]}],
    )
    lookup(payload["query"])
    return {"answer": resp.choices[0].message.content}


def anthropic_agent(payload):
    import anthropic

    client = anthropic.Anthropic(api_key="test-key")
    resp = client.messages.create(
        model="default-anthropic-model",
        max_tokens=10,
        messages=[{"role": "user", "content": payload["query"]}],
    )
    return {"answer": resp.content[0].text}


def slow_agent(payload):
    time.sleep(0.2)
    return {"answer": "late"}


def make_usage_response(text: str, prompt_tokens: int, completion_tokens: int):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        ),
    )
