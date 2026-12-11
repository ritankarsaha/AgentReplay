# Quickstart

About 5 minutes from install to a recorded run in the dashboard.

## 1. Get an API key

Sign in to the dashboard with Google, open **My agents** and click **Register agent** (name it, for example
`support-bot`). Each registered agent gets its own key and dashboard.

!!! warning "Copy the key now"
    Only a hash is stored, so the key can't be shown again. You can rotate it at any time, which invalidates the old one.

```bash
pip install agentreplay          # extras: agentreplay[anthropic], [openai], [langgraph]
export AGENTREPLAY_API_KEY=ar_...
# Only if you self-host or aren't using the default hosted API:
# export AGENTREPLAY_ENDPOINT=https://your-ingest.example.com
agentreplay doctor
```

`agentreplay doctor` verifies the key and endpoint and sends a test span (you'll see a `doctor-…` run in the
dashboard). Run it first whenever nothing shows up.

## 2. Record an agent

```python
import agentreplay
agentreplay.init()   # reads AGENTREPLAY_API_KEY and patches the anthropic / openai clients
```
<!-- sample: skip: init() with no arguments needs a real AGENTREPLAY_API_KEY, which CI must not have -->

Call it once, before your LLM client makes its first request. Optional arguments: `environment=`,
`agent_version=` (defaults to the git SHA), `framework=`, `enabled=False` (no-op mode for tests) and `redact=`.

Wrap your tools so they are recorded and replay can mock them (the sample below runs offline by pointing at a dead endpoint):

--8<-- "samples/record_tool.py"

**Long-running agents** (servers, bots) keep one run id per process by default. For a fresh, replayable run every
hour, use `agentreplay.init(run_window="hour")` or set `AGENTREPLAY_RUN_WINDOW=hour`.

See the [framework guides](guides/index.md) for what each framework records automatically.

## 3. Mark failures

Unhandled exceptions are not detected unless you opt in:

--8<-- "samples/fail_and_track.py"

A failed run is classified automatically (MAST category, diagnosis, culprit span) and shown in the dashboard.

## 4. Protect user data

Scrub traces before they leave your process with a `redact=` callback. The short version:

```bash
agentreplay redact-check trace.json --profile strict
```

Read [Security and redaction](security.md) before pointing this at production traffic.

## 5. Replay a failure locally

```bash
agentreplay replay <run_id> --entrypoint "myagent.main:run"
```

The entrypoint is a callable that takes no arguments. Every LLM and tool call is served from the recording, so this
makes zero live API calls. If your code now makes a different call you get a `ReplayDivergence` with a diff.

## 6. Generate a regression test

In the dashboard, open a failed run and click **Generate Test**, entering your entrypoint (`module.path:function`). Or from the CLI:

```bash
agentreplay generate-test <run_id> --entrypoint "myagent.main:run" --output-dir tests/regressions
pytest tests/regressions
```

## 7. Gate pull requests

In the dashboard, open a failed run, click **Gate pull requests**, enter the entrypoint, then **Register case**. Review the
generated test and **Activate** it. Then add the
[`agentreplay-gate` Action](https://github.com/ritankarsaha/AgentReplay/tree/main/.github/actions/agentreplay-gate) to your workflow.
Each PR re-runs every active case 3 times against live LLM calls with tools mocked; P0 cases must pass 3/3, P1 cases 2/3.

The same registration is available over the [HTTP API](reference/http-api.md):

```bash
curl -X POST "$AGENTREPLAY_ENDPOINT/v1/regression-cases" \
  -H "Authorization: Bearer $AGENTREPLAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"run_id": "<run_id>", "entrypoint": "myagent.main:run", "priority": "P0"}'
```

`$AGENTREPLAY_ENDPOINT` is the API base URL; the default hosted one is `https://agentreplay-ingest.fly.dev`.

## Govern what your agent may do

Optional. Give the agent an identity and a signed scope manifest; every tool call is checked against it.

```bash
pip install 'agentreplay[controlplane]'
agentreplay agent init support-bot --tools lookup_order,issue_refund --max-calls 20 --max-spend 5000
```

```python
import agentreplay
from controlplane.onboard import govern

agentreplay.init()
govern("support-bot",
       allowed_tools=["lookup_order", "issue_refund"],
       constraints={"max_tool_calls_per_task": 20, "max_spend_inr": 5000})
```
<!-- sample: skip: govern() needs a real API key and a reachable control plane -->

`govern()` is safe to call on every start. Only tools wrapped by `@agentreplay.tool` (or the LangChain/CrewAI auto-wrap) can be enforced, and `allowed_tools` must use the recorded tool names.
`max_spend_inr` is in rupees and needs a `ToolBinding(amount_arg=...)` to know which argument is the amount.

## Try it with no API key

```bash
python -m examples.byo_agent.demo
```

records and replays a plain tool-calling Anthropic agent offline (canned model responses).

## Limits (hosted)

- 1,000 spans per request, 5 MB per request body, one span of at most 1 MB (larger spans are dropped client-side with a warning).
- 600 ingest requests per minute and 30 LLM-backed actions (test generation, case registration) per hour per project; excess returns `429` with `Retry-After`.
- 5 projects per account.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Nothing in the dashboard | Run `agentreplay doctor`; check the right project is selected in the header. |
| `API key was rejected` on stderr | The key is mistyped or rotated. Rotate again on the Projects page. |
| `429` in stderr | You hit a rate limit; batches are dropped, not retried (v1). |
| Streaming calls show no output | Known limitation: streaming is recorded as a placeholder. |
