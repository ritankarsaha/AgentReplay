"""Raw Anthropic SDK: a plain tool-calling loop, recorded and replayed offline.

Run:  python -m examples.gallery.anthropic_raw

Two AgentReplay touch points, both marked `# <-- agentreplay`:
  * `agentreplay.init()` patches `anthropic.Anthropic.messages.create` (every LLM call is recorded)
  * `@agentreplay.tool` records the tool, and lets replay mock it
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import anthropic

import agentreplay  # <-- agentreplay

MODEL_CALLS: list = []  # requests that reached the (fake) model server
TOOL_RUNS: list = []  # times the real tool body ran

TOOLS = [
    {
        "name": "lookup_order",
        "description": "Look up an order's shipping status by id.",
        "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
    }
]


@agentreplay.tool  # <-- agentreplay
def lookup_order(order_id: str) -> dict:
    TOOL_RUNS.append(order_id)
    return {"order_id": order_id, "status": "shipped"}


def answer(question: str) -> str:
    # `http_client` points the SDK at a scripted fake; real code just passes its API key.
    client = anthropic.Anthropic(api_key="sk-offline", http_client=offline.anthropic_http(MODEL_CALLS))
    messages: list = [{"role": "user", "content": question}]
    for _ in range(5):
        reply = client.messages.create(model="claude-sonnet-4-6", max_tokens=256, tools=TOOLS, messages=messages)
        if reply.stop_reason != "tool_use":
            return "".join(block.text for block in reply.content if block.type == "text")
        messages.append({"role": "assistant", "content": [b.model_dump() for b in reply.content]})
        results = [
            {"type": "tool_result", "tool_use_id": b.id, "content": str(lookup_order(**b.input))}
            for b in reply.content
            if b.type == "tool_use"
        ]
        messages.append({"role": "user", "content": results})
    return "gave up"


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init())
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):  # strict replay: served from the recording
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
