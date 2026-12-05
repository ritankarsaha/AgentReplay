"""OpenAI Agents SDK: model calls are recorded; put `@function_tool` OVER `@agentreplay.tool`.

Run:  python -m examples.gallery.openai_agents

Decorator order matters: `@function_tool` must be the outer one, so the SDK sees an ordinary
function and AgentReplay still wraps the body. Tracing is switched off because it uploads to
OpenAI by default, which an offline run must never do.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import openai
from agents import Agent, OpenAIChatCompletionsModel, Runner, function_tool, set_tracing_disabled

import agentreplay  # <-- agentreplay

set_tracing_disabled(True)

MODEL_CALLS: list = []
TOOL_RUNS: list = []


@function_tool
@agentreplay.tool  # <-- agentreplay  (under @function_tool, not over it)
def lookup_order(order_id: str) -> str:
    """Look up an order's shipping status by id."""
    TOOL_RUNS.append(order_id)
    return "shipped"


def answer(question: str) -> str:
    client = openai.AsyncOpenAI(
        api_key="sk-offline", base_url=offline.BASE_URL, http_client=offline.openai_http(MODEL_CALLS, asynchronous=True)
    )
    agent = Agent(
        name="Support agent",
        instructions="Answer questions about orders.",
        tools=[lookup_order],
        model=OpenAIChatCompletionsModel(model="gpt-4o", openai_client=client),
    )
    return str(Runner.run_sync(agent, question).final_output)


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init())
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
