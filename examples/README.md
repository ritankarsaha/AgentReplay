# Examples

Runnable examples for every AgentReplay adapter. They are small on purpose: each one is a single
file you can read top to bottom and copy from.

The gallery (`gallery/`) tells one story on every framework: *"Where is order A1?"* -> the model
asks for the `lookup_order` tool -> *"Order A1 has shipped."* Each example **records** that run,
then **replays** it with the model and the tool switched off, and prints how many live model calls
and tool executions the replay needed (always 0).

**They run offline.** A scripted fake stands in for the model, so no API key, no account and no
network are needed, and nothing is sent anywhere. CI proves it: every example runs in a subprocess
with an empty environment and all outbound sockets blocked, and fails on any connection attempt
(`tests/test_examples_gallery.py`, `tests/_netguard.py`).

```bash
pip install agentreplay-sdk            # plus the framework you want to try
python -m examples.gallery.anthropic_raw     # from the repo root
```

| Example | Framework | What is recorded | What you add |
|---|---|---|---|
| [`anthropic_raw`](gallery/anthropic_raw.py) | Raw Anthropic SDK | `anthropic.Anthropic.messages.create` | `@agentreplay.tool` on your tools |
| [`openai_raw`](gallery/openai_raw.py) | Raw OpenAI SDK (and NIM / any OpenAI-compatible server) | `openai.OpenAI.chat.completions.create` | `@agentreplay.tool` on your tools |
| [`langchain_tools`](gallery/langchain_tools.py) | LangChain tools | every `BaseTool` run, automatically | nothing (no decorator) |
| [`langgraph_graph`](gallery/langgraph_graph.py) | LangGraph | one `node` span per graph step, LLM and tool spans nested under it | the callback handler passed to the graph |
| [`crewai_crew`](gallery/crewai_crew.py) | CrewAI | every tool an agent runs; model calls through LiteLLM | nothing; call `init()` before building the Crew |
| [`litellm_completion`](gallery/litellm_completion.py) | LiteLLM | `litellm.completion` / `acompletion` | `@agentreplay.tool` on your tools |
| [`openai_agents`](gallery/openai_agents.py) | OpenAI Agents SDK | model calls (chat completions) | `@function_tool` over `@agentreplay.tool` |

Lines marked `# <-- agentreplay` in each file are the *only* AgentReplay code. `_offline.py` holds
the fakes and the recording/printing helpers; it is not part of what you copy. The model in the
LangChain and LangGraph examples is the raw OpenAI SDK against the fake, so the gallery needs no
provider packages.

## Expected output

The blocks below are checked by CI against what each example really prints, so they cannot drift.
Reading the output: `spans` is the recorded timeline (indentation = nesting), and the last line is
the replay.

### Raw Anthropic SDK

`python -m examples.gallery.anthropic_raw` · needs: anthropic

<!-- expected: anthropic_raw -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   anthropic.messages.create
  tool  lookup_order
  llm   anthropic.messages.create
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### Raw OpenAI SDK (and NIM / any OpenAI-compatible server)

`python -m examples.gallery.openai_raw` · needs: openai

<!-- expected: openai_raw -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   openai.chat.completions.create
  tool  lookup_order
  llm   openai.chat.completions.create
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### LangChain tools

`python -m examples.gallery.langchain_tools` · needs: langchain-core, openai

<!-- expected: langchain_tools -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   openai.chat.completions.create
  tool  lookup_order
  llm   openai.chat.completions.create
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### LangGraph

`python -m examples.gallery.langgraph_graph` · needs: langgraph, openai

<!-- expected: langgraph_graph -->
```text
recorded run  -> Order A1 has shipped.
spans:
  node  plan
    llm   openai.chat.completions.create
  node  tools
    tool  lookup_order
  node  respond
    llm   openai.chat.completions.create
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### CrewAI

`python -m examples.gallery.crewai_crew` · needs: crewai, litellm

<!-- expected: crewai_crew -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   litellm.completion
  tool  lookup_order
  llm   litellm.completion
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### LiteLLM

`python -m examples.gallery.litellm_completion` · needs: litellm

<!-- expected: litellm_completion -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   litellm.completion
  tool  lookup_order
  llm   litellm.completion
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

### OpenAI Agents SDK

`python -m examples.gallery.openai_agents` · needs: openai-agents

<!-- expected: openai_agents -->
```text
recorded run  -> Order A1 has shipped.
spans:
  llm   openai.chat.completions.create
  tool  lookup_order
  llm   openai.chat.completions.create
replayed run  -> Order A1 has shipped. (0 live model calls, 0 tool executions)
```

## Other examples

| File | What it is |
|---|---|
| [`byo_agent/`](byo_agent/) | A bring-your-own support agent: record, replay, generate a regression test, gate CI. Offline. |
| [`resume_bot.py`](resume_bot.py) | The original dogfood agent. **Needs real API keys.** |
| [`langgraph_demo.py`](langgraph_demo.py) | Generates a node -> LLM timeline for the dashboard. **Needs real API keys.** |

## Adding an example (one per PR)

1. Copy the closest `gallery/*.py`; keep the same story and the same `main()` shape.
2. Use the fakes in `gallery/_offline.py` (add one there if your framework needs a new kind).
3. Add it to `EXAMPLES` in `tests/test_examples_gallery.py` and to the table and a section above.
4. Run `pytest tests/test_examples_gallery.py`. It fails if the output differs from this README,
   if the example touches the network, or if the replay needs a live call.
