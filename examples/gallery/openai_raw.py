"""Raw OpenAI SDK (also NVIDIA NIM and any OpenAI-compatible server), recorded and replayed offline.

Run:  python -m examples.gallery.openai_raw

Same two touch points as the Anthropic example: `agentreplay.init()` and `@agentreplay.tool`.
Pointing `base_url` at NIM / vLLM / Ollama needs no extra AgentReplay code.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import json

import openai

import agentreplay  # <-- agentreplay

MODEL_CALLS: list = []
TOOL_RUNS: list = []

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Look up an order's shipping status by id.",
            "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
        },
    }
]


@agentreplay.tool  # <-- agentreplay
def lookup_order(order_id: str) -> dict:
    TOOL_RUNS.append(order_id)
    return {"order_id": order_id, "status": "shipped"}


def answer(question: str) -> str:
    client = openai.OpenAI(
        api_key="sk-offline", base_url=offline.BASE_URL, http_client=offline.openai_http(MODEL_CALLS)
    )
    messages: list = [{"role": "user", "content": question}]
    for _ in range(5):
        reply = client.chat.completions.create(model="gpt-4o", tools=TOOLS, messages=messages)
        message = reply.choices[0].message
        if not message.tool_calls:
            return message.content or ""
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            result = lookup_order(**json.loads(call.function.arguments))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": str(result)})
    return "gave up"


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init())
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
