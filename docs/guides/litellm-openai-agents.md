# LiteLLM and OpenAI Agents SDK

## LiteLLM

`completion` and `acompletion` are recorded as `llm` spans. Decorate your tools with `@agentreplay.tool`.

!!! warning "Import order matters"
    Call `agentreplay.init()` before the first LiteLLM call. Code that did `from litellm import completion` before
    `init()` keeps the unpatched function and records nothing.

```bash
pip install "agentreplay[litellm]"
```

--8<-- "samples/litellm_offline.py"

## OpenAI Agents SDK

LLM calls are recorded through the OpenAI client. For tools, stack the decorators with `@function_tool` on the **outside**,
so the Agents SDK registers the recorded, replay-mockable function:

```bash
pip install "agentreplay[openai-agents]"
```

--8<-- "samples/openai_agents_tool.py"
