import test from "node:test";
import assert from "node:assert/strict";
import {
  AsyncBatchExporter,
  SpanCollector,
  computeFingerprint,
  getCollector,
  init,
  patchAnthropic,
  patchOpenAI,
  redactFields,
  redactPii,
  shutdown,
  unpatchAnthropic,
  unpatchOpenAI,
} from "../src/index.ts";

test("computeFingerprint is deterministic and key-order independent", () => {
  const a = computeFingerprint({ b: 2, a: { y: 1, x: 0 }, u: undefined });
  const b = computeFingerprint({ a: { x: 0, y: 1 }, b: 2 });
  assert.equal(a, b);
  assert.equal(a.length, 64);
});

test("redactPii masks nested PII fields case-insensitively", () => {
  const input = {
    model: "gpt-4o",
    user: { Email: "a@b.com", name: "Alice" },
    headers: [{ Authorization: "Bearer secret-123" }],
  };
  const redacted = redactPii(input);
  assert.deepEqual(redacted, {
    model: "gpt-4o",
    user: { Email: "[REDACTED]", name: "Alice" },
    headers: [{ Authorization: "[REDACTED]" }],
  });
});

test("redactFields supports custom field names and replacement", () => {
  const redact = redactFields(["custom_secret"], { replacement: "***" });
  assert.deepEqual(redact({ custom_secret: "123", ok: "yes" }), {
    custom_secret: "***",
    ok: "yes",
  });
});

test("SpanCollector add, drain, and clear", () => {
  const collector = new SpanCollector();
  const makeSpan = (id: string) => ({
    id,
    run_id: "run-1",
    parent_id: null,
    type: "llm" as const,
    name: "test",
    input: {},
    output: null,
    error: null,
    started_at: new Date().toISOString(),
    duration_ms: 1,
    fingerprint: "fp",
  });

  collector.add(makeSpan("1"));
  collector.add(makeSpan("2"));
  collector.add(makeSpan("3"));
  assert.equal(collector.size, 3);

  const first = collector.drain(2);
  assert.equal(first.length, 2);
  assert.equal(collector.size, 1);

  const rest = collector.drain(10);
  assert.equal(rest.length, 1);
  assert.equal(collector.size, 0);
});

test("AsyncBatchExporter sends batches to /v1/spans and flushes on shutdown", async () => {
  const collector = new SpanCollector();
  const requests: Array<{ url: string; init: RequestInit }> = [];

  const mockFetch: typeof fetch = async (input, init) => {
    requests.push({ url: String(input), init: init ?? {} });
    return new Response(JSON.stringify({ accepted: 1 }), { status: 200 });
  };

  const exporter = new AsyncBatchExporter(
    {
      apiKey: "test-key",
      endpoint: "https://ingest.example.com/",
      agentVersion: "0.1.0",
      framework: "typescript",
      projectId: "proj-1",
    },
    { collector, maxBatchSize: 2, flushIntervalMs: 60_000, fetchFn: mockFetch },
  );

  for (let i = 0; i < 3; i++) {
    collector.add({
      id: `span-${i}`,
      run_id: "run-1",
      parent_id: null,
      type: "llm",
      name: "openai.chat.completions.create",
      input: { i },
      output: { ok: true },
      error: null,
      started_at: new Date().toISOString(),
      duration_ms: 10,
      fingerprint: "fp",
    });
  }

  await exporter.shutdown();
  assert.equal(requests.length, 2);
  assert.equal(requests[0].url, "https://ingest.example.com/v1/spans");
  assert.equal(
    (requests[0].init.headers as Record<string, string>).Authorization,
    "Bearer test-key",
  );
  const body0 = JSON.parse(String(requests[0].init.body));
  const body1 = JSON.parse(String(requests[1].init.body));
  assert.equal(body0.spans.length, 2);
  assert.equal(body1.spans.length, 1);
  assert.equal(body0.project_id, "proj-1");
});

test("patchOpenAI and patchAnthropic record spans, handle errors, and unpatch cleanly", async () => {
  getCollector().clear();
  init(
    { apiKey: "k", redact: redactPii, flushIntervalMs: 60_000 },
    { fetchFn: async () => new Response('{"accepted":1}', { status: 200 }) },
  );

  const openaiClient = {
    chat: {
      completions: {
        create: async (params: Record<string, unknown>) => ({
          id: "cmpl-1",
          echo: params.model,
        }),
      },
    },
  };

  const anthropicClient = {
    messages: {
      create: async (params: Record<string, unknown>) => {
        if (params.fail) {
          throw new Error("boom");
        }
        return { id: "msg-1" };
      },
    },
  };

  assert.equal(patchOpenAI(openaiClient), true);
  assert.equal(patchAnthropic(anthropicClient), true);

  const res1 = await openaiClient.chat.completions.create({
    model: "gpt-4o",
    api_key: "should-be-redacted",
  });
  assert.deepEqual(res1, { id: "cmpl-1", echo: "gpt-4o" });

  await assert.rejects(
    () => anthropicClient.messages.create({ model: "claude-3-5-sonnet", fail: true }),
    /boom/,
  );

  const spans = getCollector().drain();
  assert.equal(spans.length, 2);
  assert.equal(spans[0].name, "openai.chat.completions.create");
  assert.equal(spans[0].type, "llm");
  assert.equal(spans[0].input.api_key, "[REDACTED]");
  assert.equal(spans[0].error, null);

  assert.equal(spans[1].name, "anthropic.messages.create");
  assert.deepEqual(spans[1].error, { type: "Error", message: "boom" });
  assert.equal(spans[1].output, null);

  unpatchOpenAI();
  unpatchAnthropic();
  await shutdown();
});
