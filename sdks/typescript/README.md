# AgentReplay TypeScript SDK

Recorder-only SDK for sending Anthropic and OpenAI spans to AgentReplay. Requires Node.js 20 or newer; provider SDKs are supplied by the application.

```ts
import Anthropic from "@anthropic-ai/sdk";
import OpenAI from "openai";
import {
  init,
  instrumentAnthropic,
  instrumentOpenAI,
  shutdown,
} from "@agentreplay/typescript";

await init({
  apiKey: process.env.AGENTREPLAY_API_KEY,
  redact: (payload) => {
    const copy = { ...payload };
    if ("messages" in copy) copy.messages = "[REDACTED]";
    return copy;
  },
});

const anthropic = instrumentAnthropic(new Anthropic());
const openai = instrumentOpenAI(new OpenAI());

try {
  await anthropic.messages.create({
    model: "claude-sonnet-4-5",
    max_tokens: 128,
    messages: [{ role: "user", content: "Hello" }],
  });
  await openai.chat.completions.create({
    model: "gpt-4o-mini",
    messages: [{ role: "user", content: "Hello" }],
  });
} finally {
  await shutdown();
}
```

`instrumentAnthropic()` records `messages.create()`. `instrumentOpenAI()` records
`chat.completions.create()` and, when available, `responses.create()`. Calls
remain asynchronous and return the provider's original result; failed calls
produce an error span and rethrow the original error. Streaming requests are
recorded with the same `{ "streaming": true }` output marker as the Python SDK.

`init()` reads `AGENTREPLAY_API_KEY`, `AGENTREPLAY_PROJECT_ID`,
`AGENTREPLAY_ENDPOINT`, `AGENTREPLAY_AGENT_VERSION`, and
`AGENTREPLAY_FRAMEWORK` when corresponding options are omitted. The default
exporter flush interval is 5 seconds and the maximum batch size is 100. Use
`await flush()` to export immediately and `await shutdown()` to stop the timer
and flush pending spans. A failed export is surfaced by `flush()` and retained
for a later retry; background failures are logged. The redaction callback
receives copies of request and object response payloads before export; the
request fingerprint is computed before redaction, matching the Python SDK.

The shared `spec/span-ingest.schema.json` defines the language-neutral
`POST /v1/spans` request and accepted-count response. The conformance fixture in
`spec/fixtures/typescript-span-batch.json` is checked by both this package and
the ingest API tests.
