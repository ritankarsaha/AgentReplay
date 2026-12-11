import agentreplay
from agentreplay.collector import get_collector

agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)


def run_agent() -> None:
    raise RuntimeError("agent gave up")


# 1. Opt in to exception tracking: the exception is recorded, then re-raised.
try:
    with agentreplay.track():
        run_agent()
except RuntimeError as exc:
    print("tracked and re-raised:", exc)

# 2. Or mark a failure explicitly, even when nothing raised.
agentreplay.fail("refund issued without approval")

names = [s.name for s in agentreplay.get_recorded_spans()]
print(names)
assert names.count("agentreplay.fail") == 2

get_collector().clear()
