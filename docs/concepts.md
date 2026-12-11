# Concepts

AgentReplay is built around one loop:

```text
record → diagnose → replay → generate test → gate
```

## Runs and spans

A **run** is one execution of your agent. It is made of **spans**, one per recorded event:

| Span type | Recorded when |
|---|---|
| `llm` | A call to a patched LLM client (Anthropic, OpenAI and compatible servers, LiteLLM). |
| `tool` | A function wrapped with `@agentreplay.tool`, or a LangChain / CrewAI tool that is auto-wrapped. |
| `node` | A LangGraph node, when you pass the callback handler. |
| `checkpoint` | A marker such as `agentreplay.fail(...)` or an explicit `checkpoint`. |

Spans are batched and sent to the ingest API from a background thread. `agentreplay.shutdown()`
flushes what is left (it also runs automatically at exit).

## Record

`agentreplay.init()` patches the LLM client libraries that are installed, so LLM calls are recorded with no
other code change. Tools need one decorator so they are recorded **and** so replay can mock them:

--8<-- "samples/record_tool.py"

The sample above is executed in CI, like every Python sample in these docs.

## Diagnose

When a run is marked as failed (an exception inside `agentreplay.track()` or an explicit
`agentreplay.fail(...)`), it is classified against the **MAST** multi-agent failure taxonomy. The
dashboard shows the category, a diagnosis, and the culprit span.

## Replay

Replay re-executes your agent's entrypoint **served entirely from the recording**: every LLM call and
every tool call returns what it returned the first time.

- Replay makes **zero live API calls** and never touches live external systems.
- If your code now makes a call that differs from the recording, replay raises a `ReplayDivergence`
  with a diff instead of silently drifting.

--8<-- "samples/replay_offline.py"

## Generate a regression test

From a failed run, AgentReplay generates a pytest file plus a fixture of the recorded tool responses and an
**assertion spec**: the behaviour a fixed agent must have (tools it must or must not call, step limits, no
exception, and an optional LLM-judge rubric). The test fails until the bug is fixed.

## Gate

A registered case is a regression test the GitHub Action runs on every PR:

- Each case runs several times (3 by default) against **live LLM calls** with **tools mocked** from the
  original failure. This is the one place replay semantics are relaxed on purpose: the model is real, the
  world is not.
- Cases have a priority. By default P0 cases must pass 3/3 trials and P1 cases 2/3.
- New cases start as `proposed` and **never gate CI until you activate them**.

## Invariants

These hold across the project and are worth knowing as a user:

1. **Replay never hits live external tools.** Tools are always mocked in replay.
2. **Redaction comes first.** Anything that records data honours your `redact=` hook before it leaves the
   process. See [Security and redaction](security.md).
3. **Framework-agnostic core.** Provider and framework specifics live in adapters.
4. **Semver for the public SDK.** The names in `agentreplay.__all__` are the public API.

## Governance (optional)

The control plane lets an agent carry an identity and a signed scope manifest. Every tool call is checked against
it; violations are denied, recorded, halt the run and lower the agent's trust score. See `agentreplay agent` in the
[CLI reference](reference/cli.md) and `govern()` in the [quickstart](quickstart.md#govern-what-your-agent-may-do).
