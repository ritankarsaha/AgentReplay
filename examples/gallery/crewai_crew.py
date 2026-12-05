"""CrewAI: every tool an agent runs is recorded, with no code on the tool.

Run:  python -m examples.gallery.crewai_crew

Touch point: `agentreplay.init()` BEFORE building the Crew. CrewAI tools are auto-wrapped (don't
also add `@agentreplay.tool`), and its model calls are recorded through LiteLLM. Here the model
is a scripted fake LiteLLM provider that speaks CrewAI's ReAct format, so no key is needed.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

from crewai import LLM, Agent, Crew, Task
from crewai.tools import tool

MODEL_CALLS: list = []
TOOL_RUNS: list = []


@tool("lookup_order")  # a plain CrewAI tool: nothing from agentreplay on it
def lookup_order(order_id: str) -> str:
    """Look up an order's shipping status by id."""
    TOOL_RUNS.append(order_id)
    return "shipped"


def answer(question: str) -> str:
    model = offline.register_litellm_fake(MODEL_CALLS, style="react")  # real code: LLM(model="gpt-4o")
    agent = Agent(
        role="Support agent",
        goal="Answer questions about orders",
        backstory="You help customers track orders.",
        tools=[lookup_order],
        llm=LLM(model=model, context_window_size=8192),
        allow_delegation=False,
        verbose=False,
    )
    task = Task(description=question, expected_output="One sentence.", agent=agent)
    return Crew(agents=[agent], tasks=[task], verbose=False).kickoff().raw


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init(); before building the Crew)
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
