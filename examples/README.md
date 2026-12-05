# Examples

Runnable examples for AgentReplay adapters and workflows.

## Offline examples (no API keys or network required)

| Example | Adapter / Feature | Command |
|---|---|---|
| [langchain_offline.py](langchain_offline.py) | LangChain `BaseTool` auto-recording & `replay_mode` | `python examples/langchain_offline.py` |

### Expected output (`langchain_offline.py`)

```text
Live output: Order ORD-42: shipped
LLM summary: Order ORD-42 is shipped.
Recorded tool spans: ['lookup_order_status']
Replay output: Order ORD-42: shipped (live calls during replay: 0)
```

## Live-model examples (require API keys)

- [langgraph_demo.py](langgraph_demo.py) — 2-node LangGraph demo using `NVIDIA_API_KEY`.
- [resume_bot.py](resume_bot.py) — Resume bullet rewriter demo using `NVIDIA_API_KEY`.
- [byo_agent/](byo_agent/) — Bring-your-own-agent starter app.