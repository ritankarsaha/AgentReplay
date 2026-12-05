"""Offline plumbing shared by the gallery examples. Not part of what you copy.

Every example tells the same story -- "Where is order A1?" -> the model asks for the
`lookup_order` tool -> the model answers "Order A1 has shipped." -- but on a different
framework, with a scripted fake in place of the real model, so each runs with no API
key and no network. The fakes live here so the example files show only the agent.
"""

from __future__ import annotations

import importlib
import json
import os
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List

# Must happen before any framework import: `agentreplay.init()` imports litellm when it is
# installed (which otherwise downloads a model-price map from GitHub), CrewAI phones home
# telemetry, and the OpenAI Agents SDK uploads traces. `setdefault` lets a user override.
for _name, _value in {
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "LITELLM_LOG": "ERROR",
    "CREWAI_DISABLE_TELEMETRY": "true",
    "CREWAI_DISABLE_TRACKING": "true",
    "OTEL_SDK_DISABLED": "true",
    "OPENAI_AGENTS_DISABLE_TRACING": "1",
}.items():
    os.environ.setdefault(_name, _value)

import httpx  # noqa: E402  (after the environment is hardened)

QUESTION = "Where is order A1?"
ANSWER = "Order A1 has shipped."
TOOL = "lookup_order"
ORDER_ARGS = {"order_id": "A1"}
# `.invalid` can never resolve (RFC 2606): even a bug cannot reach a real host.
BASE_URL = "http://offline.invalid/v1"
# The discard port. Never contacted: recorded spans are cleared before any flush.
_DEAD_ENDPOINT = "http://127.0.0.1:9"


# --- recording / replay ------------------------------------------------------------


class Recording:
    """Spans captured inside a `recording()` block."""

    spans: List[Any]

    def __init__(self) -> None:
        self.spans = []


@contextmanager
def recording() -> Iterator[Recording]:
    """`agentreplay.init()` for an offline run; hands back the spans and exports nothing."""
    import agentreplay
    from agentreplay.collector import get_collector

    agentreplay.init(
        enabled=True,
        api_key="ar_offline_example",
        endpoint=_DEAD_ENDPOINT,
        flush_interval=3600,
        agent_version="gallery",
    )
    box = Recording()
    try:
        yield box
    finally:
        box.spans = list(agentreplay.get_recorded_spans())
        get_collector().clear()  # demo only: a real app lets the exporter ship these
        agentreplay.shutdown()


def replaying(spans: List[Any]):
    """Strict replay: LLM and tool calls are served from `spans`, nothing runs live."""
    from agentreplay.replay import replay_mode

    return replay_mode([s.to_dict() for s in spans])


def outline(spans: List[Any]) -> List[str]:
    """The recorded spans as an indented tree (children under the span that ran them)."""
    ordered = sorted(spans, key=lambda s: s.started_at)
    parent = {s.id: s.parent_id for s in ordered}

    def depth(span_id: Any) -> int:
        d, cur = 0, parent.get(span_id)
        while cur in parent:
            d, cur = d + 1, parent[cur]
        return d

    return [f"{'  ' * depth(s.id)}{s.type:<5} {s.name}" for s in ordered]


def report(answer: str, rec: Recording, replayed: str, live_model_calls: int, tool_runs: int) -> None:
    """The output every example prints (and examples/README.md documents)."""
    print(f"recorded run  -> {answer}")
    print("spans:")
    for line in outline(rec.spans):
        print(f"  {line}")
    print(f"replayed run  -> {replayed} ({live_model_calls} live model calls, {tool_runs} tool executions)")


# --- fake HTTP model servers -----------------------------------------------------


def _http_lib(sdk: str) -> Any:
    """The httpx flavour an SDK expects (newer anthropic releases vendor `httpx2`)."""
    base = importlib.import_module(f"{sdk}._base_client")
    return getattr(base, "httpx2", None) or httpx


def _saw_tool_result_openai(body: Dict[str, Any]) -> bool:
    return any(m.get("role") == "tool" for m in body["messages"])


def _openai_reply(body: Dict[str, Any]) -> Dict[str, Any]:
    if _saw_tool_result_openai(body):
        message: Dict[str, Any] = {"role": "assistant", "content": ANSWER}
        finish = "stop"
    else:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": TOOL, "arguments": json.dumps(ORDER_ARGS)}}
            ],
        }
        finish = "tool_calls"
    return {
        "id": "chatcmpl-offline",
        "object": "chat.completion",
        "created": 0,
        "model": "offline",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
    }


def _anthropic_reply(body: Dict[str, Any]) -> Dict[str, Any]:
    saw_result = any(
        isinstance(m.get("content"), list) and any(b.get("type") == "tool_result" for b in m["content"])
        for m in body["messages"]
    )
    if saw_result:
        content: List[Dict[str, Any]] = [{"type": "text", "text": ANSWER}]
        stop = "end_turn"
    else:
        content = [{"type": "tool_use", "id": "toolu_1", "name": TOOL, "input": ORDER_ARGS}]
        stop = "tool_use"
    return {
        "id": "msg_offline",
        "type": "message",
        "role": "assistant",
        "model": "offline",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 7},
    }


def _http_client(sdk: str, reply: Callable[[Dict[str, Any]], Dict[str, Any]], calls: List[Any], asynchronous: bool):
    lib = _http_lib(sdk)

    def handler(request: Any) -> Any:
        calls.append(request.url.path)  # one entry per request that reached the "network"
        return lib.Response(200, json=reply(json.loads(request.content)))

    transport = lib.MockTransport(handler)
    return (lib.AsyncClient if asynchronous else lib.Client)(transport=transport)


def openai_http(calls: List[Any], asynchronous: bool = False) -> Any:
    """`http_client=` for openai.OpenAI / AsyncOpenAI: answers chat completions from a script."""
    return _http_client("openai", _openai_reply, calls, asynchronous)


def anthropic_http(calls: List[Any]) -> Any:
    """`http_client=` for anthropic.Anthropic: answers Messages API calls from a script."""
    return _http_client("anthropic", _anthropic_reply, calls, False)


# --- scripted LiteLLM provider (LiteLLM and CrewAI examples) ---------------------------


def register_litellm_fake(calls: List[Any], style: str) -> str:
    """Register a scripted LiteLLM provider and return the model name to use with it.

    style="tool_calls": native function calling (LiteLLM example).
    style="react":      ReAct text (`Action:` / `Final Answer:`), which CrewAI parses.
    """
    import litellm
    from litellm import CustomLLM
    from litellm.types.utils import ChatCompletionMessageToolCall, Choices, Function, Message

    class Scripted(CustomLLM):
        def completion(self, model, messages, model_response, **_ignored):  # type: ignore[no-untyped-def]
            calls.append(model)
            seen_result = any("shipped" in str(m.get("content")) for m in messages if m.get("role") != "system")
            if style == "react":
                text = (
                    f"Thought: I now know the final answer\nFinal Answer: {ANSWER}"
                    if seen_result
                    else f"Thought: I should look the order up.\nAction: {TOOL}\nAction Input: {json.dumps(ORDER_ARGS)}"
                )
                message, finish = Message(role="assistant", content=text), "stop"
            elif seen_result:
                message, finish = Message(role="assistant", content=ANSWER), "stop"
            else:
                call = ChatCompletionMessageToolCall(
                    id="call_1", type="function", function=Function(name=TOOL, arguments=json.dumps(ORDER_ARGS))
                )
                message, finish = Message(role="assistant", content=None, tool_calls=[call]), "tool_calls"
            model_response.choices = [Choices(index=0, message=message, finish_reason=finish)]
            model_response.model = model
            model_response.usage = litellm.Usage(prompt_tokens=12, completion_tokens=7, total_tokens=19)
            return model_response

    litellm.custom_provider_map = [{"provider": "offline", "custom_handler": Scripted()}]
    return "offline/scripted"
