"""LangGraph: node spans, with the model call and the tool call nested under their node.

Run:  python -m examples.gallery.langgraph_graph

Touch points: `agentreplay.init()`, `@agentreplay.tool`, and the callback handler passed to the
graph. The handler adds one `node` span per graph step; LLM and tool spans nest beneath it, which
is what the dashboard's timeline renders.
"""

from __future__ import annotations

from . import _offline as offline  # first: hardens the environment before frameworks import

import json
from typing import Any, Dict, List, TypedDict

import openai
from langgraph.graph import END, START, StateGraph

import agentreplay  # <-- agentreplay
from agentreplay.adapters.langgraph import AgentReplayCallbackHandler  # <-- agentreplay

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


class State(TypedDict):
    messages: List[Dict[str, Any]]
    answer: str


@agentreplay.tool  # <-- agentreplay
def lookup_order(order_id: str) -> dict:
    TOOL_RUNS.append(order_id)
    return {"order_id": order_id, "status": "shipped"}


def _client() -> openai.OpenAI:
    return openai.OpenAI(api_key="sk-offline", base_url=offline.BASE_URL, http_client=offline.openai_http(MODEL_CALLS))


def plan_node(state: State) -> Dict[str, Any]:
    """The model decides to call a tool."""
    message = _client().chat.completions.create(model="gpt-4o", tools=TOOLS, messages=state["messages"]).choices[0].message
    return {"messages": state["messages"] + [message.model_dump(exclude_none=True)]}


def tools_node(state: State) -> Dict[str, Any]:
    """Run the tool the model asked for."""
    messages = list(state["messages"])
    for call in messages[-1]["tool_calls"]:
        result = lookup_order(**json.loads(call["function"]["arguments"]))
        messages.append({"role": "tool", "tool_call_id": call["id"], "content": str(result)})
    return {"messages": messages}


def respond_node(state: State) -> Dict[str, Any]:
    """The model turns the tool result into the answer."""
    message = _client().chat.completions.create(model="gpt-4o", tools=TOOLS, messages=state["messages"]).choices[0].message
    return {"answer": message.content or ""}


def build_graph():
    # A straight line (plan -> tools -> respond) keeps the example small; real graphs add
    # conditional edges and loops, and the handler records them the same way.
    graph = StateGraph(State)
    graph.add_node("plan", plan_node)
    graph.add_node("tools", tools_node)
    graph.add_node("respond", respond_node)
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "tools")
    graph.add_edge("tools", "respond")
    graph.add_edge("respond", END)
    return graph.compile()


def answer(question: str) -> str:
    state = {"messages": [{"role": "user", "content": question}], "answer": ""}
    config = {"callbacks": [AgentReplayCallbackHandler()]}  # <-- agentreplay  (node spans)
    return build_graph().invoke(state, config=config)["answer"]


def main() -> None:
    with offline.recording() as rec:  # <-- agentreplay  (wraps agentreplay.init())
        recorded = answer(offline.QUESTION)
    calls, runs = len(MODEL_CALLS), len(TOOL_RUNS)
    with offline.replaying(rec.spans):
        replayed = answer(offline.QUESTION)
    offline.report(recorded, rec, replayed, len(MODEL_CALLS) - calls, len(TOOL_RUNS) - runs)


if __name__ == "__main__":
    main()
