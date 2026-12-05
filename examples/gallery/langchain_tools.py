"""LangChain tools: `init()` auto-records every `BaseTool` run -- no decorator needed.

Run:  python -m examples.gallery.langchain_tools

The tool below is an ordinary LangChain `@tool`. AgentReplay wraps `BaseTool.run/arun` when
`init()` runs, so its call shows up as a tool span and replay can mock it. (Don't also add
`@agentreplay.tool` to a LangChain tool: you would get two spans.)

The model here is the raw OpenAI SDK against a scripted fake, because this gallery avoids
extra provider packages; with `langchain-openai` the recorded calls are the same.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import json

import openai
from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool

MODEL_CALLS: list = []
TOOL_RUNS: list = []


@tool  # a plain LangChain tool: nothing from agentreplay on it
def lookup_order(order_id: str) -> str:
    """Look up an order's shipping status by id."""
    TOOL_RUNS.append(order_id)
    return "shipped"


def answer(question: str) -> str:
    client = openai.OpenAI(
        api_key="sk-offline", base_url=offline.BASE_URL, http_client=offline.openai_http(MODEL_CALLS)
    )
    tools = [convert_to_openai_tool(lookup_order)]
    messages: list = [{"role": "user", "content": question}]
    for _ in range(5):
        message = client.chat.completions.create(model="gpt-4o", tools=tools, messages=messages).choices[0].message
        if not message.tool_calls:
            return message.content or ""
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            result = lookup_order.invoke(json.loads(call.function.arguments))  # recorded by init()
            messages.append({"role": "tool", "tool_call_id": call.id, "content": str(result)})
    return "gave up"


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init(); call it before using tools)
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
