# AgentReplay

**The flight recorder for AI agents.** When an agent fails in production you usually can't
reproduce it. AgentReplay records every LLM call and tool call, replays the failure
deterministically on your machine, and turns it into a regression test that gates your CI.

```text
production failure → deterministic replay → regression test → CI gate
```

| Step | What happens |
|---|---|
| **Record** | One `agentreplay.init()` call patches the Anthropic and OpenAI clients (and anything OpenAI-compatible, such as NVIDIA NIM). No framework lock-in. |
| **Diagnose** | Failed runs are classified against the MAST failure taxonomy, with a diagnosis and the culprit span highlighted in the dashboard. |
| **Replay** | `agentreplay replay <run_id>` re-runs the failure locally with zero live API calls. If your code diverges from the recording you get a diff. |
| **Test** | One click generates a pytest file with the recorded tool responses and an assertion spec. |
| **Gate** | A GitHub Action runs those tests on every PR and blocks the merge on regression. |

## Where to start

<div class="grid cards" markdown>

- **New here?** Read [Concepts](concepts.md), then the [Quickstart](quickstart.md) (about 5 minutes).
- **Using a framework?** See the [framework guides](guides/index.md): Anthropic, OpenAI, LangChain, LangGraph, CrewAI, LiteLLM, OpenAI Agents SDK, Claude Code.
- **Looking something up?** The [CLI](reference/cli.md), [SDK](reference/sdk.md) and [HTTP API](reference/http-api.md) references are generated from the source.
- **Running it yourself?** [Self-hosting](self-hosting.md) and the [security and redaction](security.md) guide.

</div>

!!! warning "Early alpha"
    The record → classify → replay → generate-test → CI-gate loop works end to end. Known limits:
    streaming responses are recorded as a placeholder (not assembled), and the SDK is Python only.

## Licensing

The SDK (`agentreplay/`), examples, tests and the `agentreplay-gate` Action are Apache-2.0. The hosted
service components (`ingest/`, `web/`) are source-available. See the
[README](https://github.com/ritankarsaha/AgentReplay#repository-layout-and-licensing) for the full table.
