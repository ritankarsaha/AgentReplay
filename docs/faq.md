# FAQ

## Why is nothing showing up in the dashboard?

Run `agentreplay doctor`. It checks your key and endpoint and sends a test span (a `doctor-…` run should appear). Also check that the right
project is selected in the dashboard header, and that you called `agentreplay.init()` before the first LLM call.

## Does replay call the LLM or my tools?

No. `agentreplay replay` serves every LLM and tool call from the recording, so it makes zero live API calls. If your code now makes a different call,
you get a `ReplayDivergence` with a diff.

## Then why does the CI gate call the LLM?

The gate has a different job: it checks whether your **current** agent code still handles the failure. It runs each case several times with **live LLM calls**
and **mocked tools**. P0 cases must pass 3/3 trials and P1 cases 2/3 by default.

## My new regression case isn't blocking PRs.

New cases start as `proposed` and never gate CI until you **Activate** them (dashboard, or `PATCH /v1/regression-cases/<id>` with `{"status": "active"}`).

## Can I record streaming responses?

Not yet. Streaming calls are recorded as a placeholder and show no output.

## Is it Python only?

Yes for now, the SDK is Python only. The ingest API is plain HTTP, see the [HTTP API reference](reference/http-api.md).

## What do I need to record my framework?

See the [framework guides](guides/index.md). For Anthropic, OpenAI and LiteLLM, add `@agentreplay.tool` to your tools. LangChain and CrewAI tools are
wrapped automatically.

## I get two spans for one tool.

You decorated a tool that is already auto-wrapped (LangChain `BaseTool` or a CrewAI tool). Remove one of the two.

## I see `429` on stderr.

You hit a rate limit (600 ingest requests per minute and 30 LLM-backed actions per hour per project on the hosted service). Batches are dropped, not retried.

## Is my data safe?

Use the `redact=` hook so data is scrubbed before it leaves your process. Read [Security and redaction](security.md), including the limits.

## Can I run it on my own infrastructure?

Yes: see [Self-hosting](self-hosting.md). `ingest/` and `web/` are source-available under their own licenses.

## Where do I ask questions or report bugs?

Use [GitHub Discussions](https://github.com/ritankarsaha/AgentReplay/discussions) for questions and the
[issue templates](https://github.com/ritankarsaha/AgentReplay/issues/new/choose) for bugs. Include the output of `agentreplay doctor` and a minimal reproduction.
