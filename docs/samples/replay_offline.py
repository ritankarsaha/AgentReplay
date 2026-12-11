import agentreplay
from agentreplay.collector import get_collector
from agentreplay.replay import replay_mode

agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)

CALLS = []


@agentreplay.tool
def lookup_order(order_id: str) -> dict:
    CALLS.append(order_id)  # stands in for a live system, e.g. your order database
    return {"order_id": order_id, "status": "shipped"}


# Record: the real tool runs once.
print("recorded:", lookup_order("A1"))
spans = [s.to_dict() for s in agentreplay.get_recorded_spans()]
get_collector().clear()

# Replay: the tool is served from the recording and the live function never runs.
with replay_mode(spans):
    print("replayed:", lookup_order("A1"))

assert CALLS == ["A1"], "the live tool must only have run during the recording"
