"""LiteLLM: `litellm.completion` is recorded once `init()` has run.

Run:  python -m examples.gallery.litellm_completion

LiteLLM fronts 100+ providers, so this one patch covers any model behind it (and CrewAI's
non-OpenAI/Anthropic models). Call `init()` BEFORE `from litellm import completion`-style
imports bind the function; `litellm.completion(...)` attribute access, as below, is always safe.
The model is a scripted fake provider registered with LiteLLM, so nothing leaves the process.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import json

import litellm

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
    model = offline.register_litellm_fake(MODEL_CALLS, style="tool_calls")  # real code: "gpt-4o", etc.
    messages: list = [{"role": "user", "content": question}]
    for _ in range(5):
        message = litellm.completion(model=model, messages=messages, tools=TOOLS).choices[0].message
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
