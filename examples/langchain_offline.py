"""Offline LangChain adapter example for AgentReplay (no API keys or network).

Usage (from repo root):
    python examples/langchain_offline.py
"""
from __future__ import annotations

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.tools import tool

import agentreplay
from agentreplay.adapters.langchain import unpatch_langchain_tools
from agentreplay.replay import replay_mode

_LIVE_CALLS: list[str] = []


@tool
def lookup_order_status(order_id: str) -> str:
    """Return a deterministic order status for the given order ID."""
    _LIVE_CALLS.append(order_id)
    return f"Order {order_id}: shipped"


def main() -> None:
    agentreplay.init(api_key="ar_offline_demo", enabled=True, flush_interval=3600)
    try:
        llm = FakeListChatModel(responses=["Order ORD-42 is shipped."])
        live_tool_output = lookup_order_status.invoke({"order_id": "ORD-42"})
        reply = llm.invoke(f"Summarize: {live_tool_output}").content

        spans = agentreplay.get_recorded_spans()
        tool_spans = [s for s in spans if s.type == "tool"]

        print(f"Live output: {live_tool_output}")
        print(f"LLM summary: {reply}")
        print(f"Recorded tool spans: {[s.name for s in tool_spans]}")

        _LIVE_CALLS.clear()
        with replay_mode(spans):
            replayed_output = lookup_order_status.invoke({"order_id": "ORD-42"})

        assert replayed_output == live_tool_output
        assert _LIVE_CALLS == [], "tool body must not execute during replay"
        print(f"Replay output: {replayed_output} (live calls during replay: {len(_LIVE_CALLS)})")
    finally:
        agentreplay.shutdown()
        unpatch_langchain_tools()


if __name__ == "__main__":
    main()