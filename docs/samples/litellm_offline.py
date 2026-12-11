import litellm

import agentreplay
from agentreplay.collector import get_collector

# Call init() BEFORE the first litellm call: code that already did
# `from litellm import completion` keeps the unpatched function.
agentreplay.init(api_key="ar_demo", endpoint="http://127.0.0.1:9", flush_interval=3600)

# mock_response makes LiteLLM answer locally, so no provider key or network is needed.
reply = litellm.completion(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Where is order A1?"}],
    mock_response="Order A1 has shipped.",
)
print(reply.choices[0].message.content)

spans = agentreplay.get_recorded_spans()
print([(s.type, s.name) for s in spans])
assert any(s.type == "llm" for s in spans)

get_collector().clear()
