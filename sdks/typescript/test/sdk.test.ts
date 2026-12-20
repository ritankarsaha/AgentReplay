import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { Ajv2020 } from "ajv/dist/2020.js";
import type { AnySchema } from "ajv";
import {
  flush,
  getRecordedSpans,
  getRunId,
  init,
  instrumentAnthropic,
  instrumentOpenAI,
  shutdown,
  type InitOptions,
  type Span,
} from "../src/index.ts";

const fixtureUrl = new URL("../../../spec/fixtures/typescript-span-batch.json", import.meta.url);
const schemaUrl = new URL("../../../spec/span-ingest.schema.json", import.meta.url);

async function loadJson(url: URL): Promise<unknown> {
  return JSON.parse(await readFile(url, "utf8")) as unknown;
}

function createAjv() {
  return new Ajv2020({
    allErrors: true,
    strict: false,
    formats: {
      "date-time": (value: string) =>
        /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(value) &&
        !Number.isNaN(Date.parse(value)),
    },
  });
}

async function compileRequestValidator() {
  const schema = await loadJson(schemaUrl);
  return createAjv().compile(schema as AnySchema);
}

function makeFetch() {
  const requests: Array<{ url: string; init: RequestInit; body: Record<string, unknown> }> = [];
  const fetch: typeof globalThis.fetch = async (input, init) => {
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
    requests.push({ url: String(input), init: init ?? {}, body });
    const accepted = Array.isArray(body.spans) ? body.spans.length : 0;
    return new Response(JSON.stringify({ accepted }), { status: 202 });
  };
  return { fetch, requests };
}

async function startRecorder(options: Partial<InitOptions> = {}) {
  const transport = makeFetch();
  await init({
    apiKey: "test-key",
    endpoint: "https://ingest.example.test",
    projectId: "project-ts",
    flushIntervalMs: 60_000,
    fetch: transport.fetch,
    ...options,
  });
  return transport;
}

test("shared protocol fixture conforms to the JSON Schema", async () => {
  const schema = await loadJson(schemaUrl);
  const fixture = await loadJson(fixtureUrl);
  const ajv = createAjv();
  const validate = ajv.compile(schema as AnySchema);

  assert.equal(validate(fixture), true, JSON.stringify(validate.errors));
  const negativeDuration = structuredClone(fixture) as {
    spans: Array<Record<string, unknown>>;
  };
  negativeDuration.spans[0].duration_ms = -1;
  assert.equal(validate(negativeDuration), false);
  const invalidDate = structuredClone(fixture) as {
    spans: Array<Record<string, unknown>>;
  };
  invalidDate.spans[0].started_at = "not-a-timestamp";
  assert.equal(validate(invalidDate), false);
  const primitiveOutput = structuredClone(fixture) as {
    spans: Array<Record<string, unknown>>;
  };
  primitiveOutput.spans[0].output = ["ok", 1];
  assert.equal(validate(primitiveOutput), true);
  const validateResponse = ajv.compile(
    (schema as { $defs: Record<string, AnySchema> }).$defs.IngestResponse,
  );
  assert.equal(validateResponse({ accepted: 1 }), true);
  assert.equal(validateResponse({ accepted: -1 }), false);
});

test("Anthropic instrumentation exports viewer-compatible spans with redaction", async () => {
  const transport = await startRecorder({
    redact: (payload) => {
      const copy = { ...payload };
      if ("messages" in copy) copy.messages = "[REDACTED]";
      if ("content" in copy) copy.content = "[REDACTED]";
      return copy;
    },
  });
  const response = {
    id: "msg_123",
    content: [{ type: "text", text: "private response" }],
    usage: { input_tokens: 2, output_tokens: 3 },
  };
  const client = {
    messages: {
      create: async (request: Record<string, unknown>) => {
        assert.equal(request.model, "claude-sonnet-4-5");
        return response;
      },
    },
  };
  instrumentAnthropic(client);
  const runId = getRunId();

  try {
    assert.equal(await client.messages.create({
      model: "claude-sonnet-4-5",
      messages: [{ role: "user", content: "private prompt" }],
      timeout: 1_000,
    }), response);
    await flush();

    assert.equal(transport.requests.length, 1);
    const validate = await compileRequestValidator();
    assert.equal(
      validate(transport.requests[0].body),
      true,
      JSON.stringify(validate.errors),
    );
    assert.equal(transport.requests[0].url, "https://ingest.example.test/v1/spans");
    const headers = new Headers(transport.requests[0].init.headers);
    assert.equal(headers.get("authorization"), "Bearer test-key");
    assert.equal(headers.get("content-type"), "application/json");
    assert.deepEqual(transport.requests[0].body.project_id, "project-ts");
    const [span] = transport.requests[0].body.spans as Span[];
    assert.equal(span.type, "llm");
    assert.equal(span.name, "anthropic.messages.create");
    assert.equal(span.run_id, runId);
    assert.equal(span.parent_id, null);
    assert.equal(span.input.messages, "[REDACTED]");
    assert.equal("timeout" in span.input, false);
    assert.equal((span.output as Record<string, unknown>).content, "[REDACTED]");
    assert.match(span.started_at, /^\d{4}-\d\d-\d\dT/);
    assert.equal(span.duration_ms >= 0, true);
    assert.match(span.fingerprint, /^[0-9a-f]{64}$/);
  } finally {
    await shutdown();
  }
});

test("OpenAI instrumentation records failures and rethrows the original error", async () => {
  const transport = await startRecorder();
  const failure = new Error("provider unavailable");
  const client = {
    chat: {
      completions: {
        create: async (_request: Record<string, unknown>) => {
          throw failure;
        },
      },
    },
    responses: {
      create: async (_request: Record<string, unknown>) => ({ id: "resp_1" }),
    },
  };
  instrumentOpenAI(client);

  try {
    await assert.rejects(
      client.chat.completions.create({ model: "gpt-4o-mini", messages: [] }),
      (error: unknown) => error === failure,
    );
    await flush();

    const [span] = transport.requests[0].body.spans as Span[];
    assert.equal(span.name, "openai.chat.completions.create");
    assert.equal(span.output, null);
    assert.deepEqual(span.error, { type: "Error", message: "provider unavailable" });
  } finally {
    await shutdown();
  }
});

test("OpenAI Responses API is instrumented and batches spans", async () => {
  const transport = await startRecorder({ maxBatchSize: 1 });
  const client = {
    responses: {
      create: async (request: Record<string, unknown>) => ({ id: request.model }),
    },
  };
  instrumentOpenAI(client);

  try {
    await client.responses.create({ model: "gpt-4.1", input: "one" });
    await client.responses.create({ model: "gpt-4.1", input: "two" });
    await flush();

    assert.equal(transport.requests.length, 2);
    assert.equal(
      (transport.requests[0].body.spans as Span[])[0].name,
      "openai.responses.create",
    );
    assert.deepEqual(getRecordedSpans(), []);
  } finally {
    await shutdown();
  }
});

test("background timer flushes spans asynchronously", async () => {
  const transport = await startRecorder({ flushIntervalMs: 10 });
  const client = {
    messages: {
      create: async (_request: Record<string, unknown>) => ({ id: "msg_timer" }),
    },
  };
  instrumentAnthropic(client);

  try {
    await client.messages.create({ model: "claude-sonnet-4-5", messages: [] });
    const deadline = Date.now() + 2_000;
    while (transport.requests.length === 0 && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(transport.requests.length, 1);
  } finally {
    await shutdown();
  }
});

test("shutdown flushes spans that have not reached the timer", async () => {
  const transport = await startRecorder({ flushIntervalMs: 60_000 });
  const client = {
    messages: {
      create: async (_request: Record<string, unknown>) => ({ id: "msg_shutdown" }),
    },
  };
  instrumentAnthropic(client);

  await client.messages.create({ model: "claude-sonnet-4-5", messages: [] });
  await shutdown();
  assert.equal(transport.requests.length, 1);
});

test("failed exports preserve spans for a later flush", async () => {
  let failOnce = true;
  const fetch: typeof globalThis.fetch = async () => {
    if (failOnce) {
      failOnce = false;
      return new Response("temporarily unavailable", { status: 503 });
    }
    return new Response(JSON.stringify({ accepted: 1 }), { status: 202 });
  };
  await init({
    apiKey: "test-key",
    endpoint: "https://ingest.example.test",
    flushIntervalMs: 60_000,
    fetch,
  });
  const client = {
    messages: {
      create: async (_request: Record<string, unknown>) => ({ id: "msg_retry" }),
    },
  };
  instrumentAnthropic(client);

  try {
    await client.messages.create({ model: "claude-sonnet-4-5", messages: [] });
    await assert.rejects(flush(), /ingest returned 503/);
    assert.equal(getRecordedSpans().length, 1);
    await flush();
    assert.equal(getRecordedSpans().length, 0);
  } finally {
    await shutdown();
  }
});
