# Anthropic and OpenAI

`agentreplay.init()` patches the `anthropic` and `openai` clients that are installed, so every
`messages.create` / `chat.completions.create` call is recorded. This also covers anything OpenAI-compatible,
such as NVIDIA NIM: point the OpenAI client at the compatible server and it is recorded the same way.

```bash
pip install "agentreplay[anthropic]"    # or "agentreplay[openai]"
```

## A complete agent

The example below is a plain tool-calling Anthropic agent. The two lines of AgentReplay are the `init()` call
(made by the caller) and the `@agentreplay.tool` decorator on the tool:

```python
--8<-- "examples/byo_agent/agent.py"
```

The repository ships an offline demo that records this agent against canned model responses and then replays it
with zero live calls:

```bash
python -m examples.byo_agent.demo
```

## What gets recorded

- Each LLM call becomes an `llm` span (`anthropic.messages.create`, and so on).
- Each `@agentreplay.tool` function becomes a `tool` span. Wrap every tool that touches the outside world: during
  replay, wrapped tools are mocked from the recording, and unwrapped ones would run live.

## Limits

- Streaming calls are recorded as a placeholder, so they show no output in the dashboard.
- Install the matching extra (`agentreplay[anthropic]` or `agentreplay[openai]`) so the client library is present
  when `init()` patches it.
