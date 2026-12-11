from agents import function_tool

import agentreplay

agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)


# Order matters: @function_tool goes OVER @agentreplay.tool, so the Agents SDK
# registers the recorded (and replay-mockable) function.
@function_tool
@agentreplay.tool
def lookup_order(order_id: str) -> str:
    """Look up the shipping status of an order."""
    return f"{order_id}: shipped"


print(lookup_order.name)
assert lookup_order.name == "lookup_order"
