import agentreplay
from agentreplay.collector import get_collector

# A dead endpoint keeps this sample offline: spans are recorded in memory and
# never sent anywhere. In real code, drop `endpoint` and set AGENTREPLAY_API_KEY.
agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)


@agentreplay.tool
def search_orders(customer_id: str) -> list:
    return [{"order_id": "A1", "status": "shipped"}]


orders = search_orders("c_42")

spans = agentreplay.get_recorded_spans()
print([(s.type, s.name) for s in spans])  # [('tool', 'search_orders')]
assert [(s.type, s.name) for s in spans] == [("tool", "search_orders")]
assert orders == [{"order_id": "A1", "status": "shipped"}]

get_collector().clear()  # demo only: nothing to export
