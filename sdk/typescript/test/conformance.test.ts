import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { AsyncBatchExporter, SpanCollector } from "../src/index.ts";

const __dirname = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(__dirname, "../../..");

const spec = JSON.parse(readFileSync(resolve(repoRoot, "spec/ingest-v1.json"), "utf8"));
const validBatches = JSON.parse(
  readFileSync(resolve(repoRoot, "spec/conformance/valid_batches.json"), "utf8"),
);
const invalidBatches = JSON.parse(
  readFileSync(resolve(repoRoot, "spec/conformance/invalid_batches.json"), "utf8"),
);

const VALID_SPAN_TYPES = new Set(spec.components.schemas.Span.properties.type.enum);
const REQUIRED_SPAN_FIELDS: string[] = spec.components.schemas.Span.required;

function validateBatch(payload: unknown): string[] {
  const errors: string[] = [];
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
    return ["payload must be an object"];
  }
  const obj = payload as Record<string, unknown>;
  if (!Array.isArray(obj.spans)) {
    return ["spans must be an array"];
  }
  if (obj.spans.length > 5000) {
    errors.push("spans exceeds maxItems 5000");
  }
  for (let i = 0; i < obj.spans.length; i++) {
    const span = obj.spans[i] as Record<string, unknown>;
    for (const field of REQUIRED_SPAN_FIELDS) {
      if (span[field] === undefined) {
        errors.push(`spans[${i}] missing required field: ${field}`);
      }
    }
    if (typeof span.type !== "string" || !VALID_SPAN_TYPES.has(span.type)) {
      errors.push(`spans[${i}].type invalid: ${String(span.type)}`);
    }
    if (typeof span.duration_ms !== "number" || span.duration_ms < 0) {
      errors.push(`spans[${i}].duration_ms must be >= 0`);
    }
    if (typeof span.started_at !== "string" || Number.isNaN(Date.parse(span.started_at))) {
      errors.push(`spans[${i}].started_at must be ISO date-time`);
    }
  }
  return errors;
}

test("conformance: all valid_batches.json pass spec/ingest-v1.json", () => {
  for (const entry of validBatches) {
    const errors = validateBatch(entry.payload);
    assert.deepEqual(errors, [], `Expected valid batch "${entry.description}" to pass`);
  }
});

test("conformance: all invalid_batches.json fail spec/ingest-v1.json", () => {
  for (const entry of invalidBatches) {
    const errors = validateBatch(entry.payload);
    assert.ok(errors.length > 0, `Expected invalid batch "${entry.description}" to fail`);
  }
});

test("conformance: TypeScript SDK exporter output conforms to spec/ingest-v1.json", async () => {
  const collector = new SpanCollector();
  let capturedBody: unknown = null;

  const exporter = new AsyncBatchExporter(
    { apiKey: "k", agentVersion: "0.1.0", framework: "typescript" },
    {
      collector,
      flushIntervalMs: 60_000,
      fetchFn: async (_url, init) => {
        capturedBody = JSON.parse(String(init?.body));
        return new Response('{"accepted":1}', { status: 200 });
      },
    },
  );

  collector.add({
    id: "span-ts-1",
    run_id: "run-ts-1",
    parent_id: null,
    type: "llm",
    name: "openai.chat.completions.create",
    input: { model: "gpt-4o" },
    output: { id: "cmpl-1" },
    error: null,
    started_at: new Date().toISOString(),
    duration_ms: 42.5,
    fingerprint: "a".repeat(64),
  });

  await exporter.shutdown();
  assert.deepEqual(validateBatch(capturedBody), []);
});
