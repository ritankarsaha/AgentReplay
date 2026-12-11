# Framework guides

`agentreplay.init()` records different things depending on what you use. Run
`agentreplay doctor --entrypoint myagent.main:run` to see which frameworks are installed in your
environment and to check that replay can import your entrypoint.

| You use | Recorded automatically | You add |
|---|---|---|
| [`anthropic`, `openai`](anthropic-openai.md) (including NVIDIA NIM and any OpenAI-compatible server) | every LLM call | `@agentreplay.tool` on your tool functions |
| [`litellm`](litellm-openai-agents.md) | `completion` / `acompletion` | `@agentreplay.tool` on tools |
| [LangChain / LangGraph](langchain-langgraph.md) | every `BaseTool` run (tool spans, replay-mockable) | the callback handler, for node spans |
| [CrewAI](crewai.md) | every tool an agent runs; LLM calls via the provider SDK or LiteLLM | nothing. Call `init()` **before** building the Crew |
| [OpenAI Agents SDK](litellm-openai-agents.md) | LLM calls | `@function_tool` **over** `@agentreplay.tool` |
| [Claude Code](claude-code.md) | every prompt and tool call, through hooks | `agentreplay claude-code install` |

## Rules that apply everywhere

- Call `agentreplay.init()` **before** the first LLM client call. Code that did
  `from litellm import completion` before `init()` keeps the unpatched function.
- Don't both auto-wrap and hand-decorate the same LangChain or CrewAI tool: you would get two spans.
- Streaming responses are recorded as a placeholder, not assembled.
- Replay never hits live tools. Anything you want replay to mock must go through a recorded tool.
