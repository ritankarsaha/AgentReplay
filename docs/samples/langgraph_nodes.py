from typing import TypedDict

from langgraph.graph import END, START, StateGraph

import agentreplay
from agentreplay.adapters.langgraph import AgentReplayCallbackHandler
from agentreplay.collector import get_collector

agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)


class State(TypedDict):
    question: str
    answer: str


def plan(state: State) -> dict:
    return {"answer": "looking up"}


def respond(state: State) -> dict:
    return {"answer": f"answer to: {state['question']}"}


graph = StateGraph(State)
graph.add_node("plan", plan)
graph.add_node("respond", respond)
graph.add_edge(START, "plan")
graph.add_edge("plan", "respond")
graph.add_edge("respond", END)

result = graph.compile().invoke(
    {"question": "Where is order A1?", "answer": ""},
    config={"callbacks": [AgentReplayCallbackHandler()]},
)
print(result["answer"])

spans = agentreplay.get_recorded_spans()
print([(s.type, s.name) for s in spans])
assert {s.name for s in spans if s.type == "node"} >= {"plan", "respond"}

get_collector().clear()
