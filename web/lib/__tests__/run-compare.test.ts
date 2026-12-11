import assert from "node:assert/strict";
import test from "node:test";

import type { SpanOut, SpanType } from "../api.ts";
import { buildCompareHref, compareRuns, deepEqual, diffValues } from "../run-compare.ts";

const BASE_MS = Date.UTC(2026, 10, 6, 9, 0, 0);

function makeSpan(
  overrides: Partial<SpanOut> & { id: string; name: string },
  offsetMs = 0
): SpanOut {
  return {
    run_id: "run-1",
    parent_id: null,
    type: "tool" as SpanType,
    input: {},
    output: null,
    error: null,
    started_at: new Date(BASE_MS + offsetMs).toISOString(),
    duration_ms: 10,
    fingerprint: null,
    ...overrides,
  };
}

test("empty runs produce an empty comparison", () => {
  const result = compareRuns([], []);
  assert.deepEqual(result.rows, []);
  assert.deepEqual(result.summary, {
    total: 0,
    unchanged: 0,
    changed: 0,
    added: 0,
    removed: 0,
    reordered: 0,
    outputDiffCount: 0,
  });
});

test("recording vs replay ignores span IDs, timestamps, durations, and object key order", () => {
  const recording: SpanOut[] = [
    makeSpan(
      {
        id: "rec-llm-1",
        run_id: "rec-run",
        type: "llm",
        name: "openai.chat.completions.create",
        input: { model: "gpt-4o", messages: [{ role: "user", content: "book flight" }] },
        output: { tool_calls: [{ name: "search_flights", city: "NYC" }], usage: { total_tokens: 42 } },
        duration_ms: 1420,
        fingerprint: "fp-llm-1",
      },
      0
    ),
    makeSpan(
      {
        id: "rec-tool-1",
        run_id: "rec-run",
        type: "tool",
        name: "search_flights",
        input: { from: "SFO", to: "NYC" },
        output: { flights: ["AA100", "UA200"] },
        duration_ms: 380,
        fingerprint: "fp-search-nyc",
      },
      1425
    ),
  ];

  // Replay ran later, with different UUIDs, 1ms mocked latencies, and reordered JSON keys.
  const replay: SpanOut[] = [
    makeSpan(
      {
        id: "rep-llm-1",
        run_id: "rep-run",
        type: "llm",
        name: "openai.chat.completions.create",
        input: { messages: [{ content: "book flight", role: "user" }], model: "gpt-4o" },
        output: { usage: { total_tokens: 42 }, tool_calls: [{ city: "NYC", name: "search_flights" }] },
        duration_ms: 1,
        fingerprint: "fp-llm-1",
      },
      60_000
    ),
    makeSpan(
      {
        id: "rep-tool-1",
        run_id: "rep-run",
        type: "tool",
        name: "search_flights",
        input: { to: "NYC", from: "SFO" },
        output: { flights: ["AA100", "UA200"] },
        duration_ms: 1,
        fingerprint: "fp-search-nyc",
      },
      60_002
    ),
  ];

  const { rows, summary } = compareRuns(recording, replay);
  assert.equal(rows.length, 2);
  assert.equal(summary.unchanged, 2);
  assert.equal(summary.changed, 0);
  assert.equal(rows[0].reordered, false);
  assert.equal(rows[0].durationDeltaMs, -1419);
  assert.equal(rows[1].durationDeltaMs, -379);
});

test("correctly aligns parallel tool calls even when execution order swaps", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l-node", type: "node", name: "agent", fingerprint: "fp-node" }, 0),
    makeSpan(
      {
        id: "l-llm",
        parent_id: "l-node",
        type: "llm",
        name: "anthropic.messages.create",
        input: { step: 1 },
        output: { stop_reason: "tool_use" },
        fingerprint: "fp-llm-1",
      },
      10
    ),
    makeSpan(
      {
        id: "l-t1",
        parent_id: "l-node",
        type: "tool",
        name: "search_flights",
        input: { to: "NYC" },
        output: { price: 320 },
        fingerprint: "fp-nyc",
      },
      50
    ),
    makeSpan(
      {
        id: "l-t2",
        parent_id: "l-node",
        type: "tool",
        name: "search_flights",
        input: { to: "SFO" },
        output: { price: 410 },
        fingerprint: "fp-sfo",
      },
      52
    ),
    makeSpan(
      {
        id: "l-t3",
        parent_id: "l-node",
        type: "tool",
        name: "get_weather",
        input: { city: "NYC" },
        output: { temp_f: 65 },
        fingerprint: "fp-weather",
      },
      54
    ),
  ];

  // Right executes the exact same 3 parallel tool calls in reversed async order.
  const right: SpanOut[] = [
    makeSpan({ id: "r-node", type: "node", name: "agent", fingerprint: "fp-node" }, 0),
    makeSpan(
      {
        id: "r-llm",
        parent_id: "r-node",
        type: "llm",
        name: "anthropic.messages.create",
        input: { step: 1 },
        output: { stop_reason: "tool_use" },
        fingerprint: "fp-llm-1",
      },
      5
    ),
    makeSpan(
      {
        id: "r-t3",
        parent_id: "r-node",
        type: "tool",
        name: "get_weather",
        input: { city: "NYC" },
        output: { temp_f: 65 },
        fingerprint: "fp-weather",
      },
      10
    ),
    makeSpan(
      {
        id: "r-t2",
        parent_id: "r-node",
        type: "tool",
        name: "search_flights",
        input: { to: "SFO" },
        output: { price: 410 },
        fingerprint: "fp-sfo",
      },
      11
    ),
    makeSpan(
      {
        id: "r-t1",
        parent_id: "r-node",
        type: "tool",
        name: "search_flights",
        input: { to: "NYC" },
        output: { price: 320 },
        fingerprint: "fp-nyc",
      },
      12
    ),
  ];

  const { rows, summary } = compareRuns(left, right);
  assert.equal(summary.total, 5);
  assert.equal(summary.unchanged, 5);
  assert.equal(summary.changed, 0);
  assert.equal(summary.added, 0);
  assert.equal(summary.removed, 0);

  const byLeftId = new Map(rows.map((r) => [r.left?.id, r]));
  assert.equal(byLeftId.get("l-t1")?.right?.id, "r-t1");
  assert.equal(byLeftId.get("l-t2")?.right?.id, "r-t2");
  assert.equal(byLeftId.get("l-t3")?.right?.id, "r-t3");
  assert.equal(byLeftId.get("l-llm")?.reordered, false);
  assert.equal(byLeftId.get("l-t1")?.reordered, true);
  assert.equal(byLeftId.get("l-t3")?.reordered, true);
});

test("aligns parallel tool calls when one input changes, one output changes, and one call is added", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l-llm", type: "llm", name: "chat", fingerprint: "fp-llm" }, 0),
    makeSpan(
      {
        id: "l-a",
        type: "tool",
        name: "search",
        input: { query: "flights" },
        output: { count: 3 },
        fingerprint: "fp-a",
      },
      10
    ),
    makeSpan(
      {
        id: "l-b",
        type: "tool",
        name: "weather",
        input: { city: "DEL" },
        output: { rain: false },
        fingerprint: "fp-b-v1",
      },
      12
    ),
  ];

  const right: SpanOut[] = [
    makeSpan({ id: "r-llm", type: "llm", name: "chat", fingerprint: "fp-llm" }, 0),
    makeSpan(
      {
        id: "r-b",
        type: "tool",
        name: "weather",
        input: { city: "DEL", units: "c" },
        output: { rain: true },
        fingerprint: "fp-b-v2",
      },
      10
    ),
    makeSpan(
      {
        id: "r-a",
        type: "tool",
        name: "search",
        input: { query: "flights" },
        output: { count: 5 },
        fingerprint: "fp-a",
      },
      12
    ),
    makeSpan(
      {
        id: "r-c",
        type: "tool",
        name: "book",
        input: { id: "6E-201" },
        output: { ok: true },
        fingerprint: "fp-c",
      },
      20
    ),
  ];

  const { rows, summary } = compareRuns(left, right);
  assert.equal(summary.changed, 2);
  assert.equal(summary.added, 1);
  assert.equal(summary.removed, 0);

  const searchRow = rows.find((r) => r.left?.id === "l-a")!;
  assert.equal(searchRow.right?.id, "r-a");
  assert.equal(searchRow.kind, "changed");
  assert.equal(searchRow.inputChanged, false);
  assert.equal(searchRow.outputChanged, true);
  assert.deepEqual(searchRow.outputDiffs.diffs, [
    { path: "$.count", kind: "changed", left: 3, right: 5 },
  ]);

  const weatherRow = rows.find((r) => r.left?.id === "l-b")!;
  assert.equal(weatherRow.right?.id, "r-b");
  assert.equal(weatherRow.kind, "changed");
  assert.equal(weatherRow.inputChanged, true);
  assert.equal(weatherRow.outputChanged, true);

  const addedRow = rows.find((r) => r.right?.id === "r-c")!;
  assert.equal(addedRow.kind, "added");
  assert.equal(addedRow.left, null);
});

test("aligns parallel async node branches and keeps each branch's child tools isolated", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l-b1", type: "node", name: "fetch_flights", fingerprint: "fp-n1" }, 0),
    makeSpan(
      {
        id: "l-b1-t",
        parent_id: "l-b1",
        type: "tool",
        name: "search",
        input: { kind: "flight" },
        output: { items: ["6E"] },
        fingerprint: "fp-t1",
      },
      5
    ),
    makeSpan({ id: "l-b2", type: "node", name: "fetch_hotels", fingerprint: "fp-n2" }, 2),
    makeSpan(
      {
        id: "l-b2-t",
        parent_id: "l-b2",
        type: "tool",
        name: "search",
        input: { kind: "hotel" },
        output: { items: ["Taj"] },
        fingerprint: "fp-t2",
      },
      6
    ),
  ];

  // Right runs fetch_hotels first and modifies fetch_flights's tool output.
  const right: SpanOut[] = [
    makeSpan({ id: "r-b2", type: "node", name: "fetch_hotels", fingerprint: "fp-n2" }, 0),
    makeSpan(
      {
        id: "r-b2-t",
        parent_id: "r-b2",
        type: "tool",
        name: "search",
        input: { kind: "hotel" },
        output: { items: ["Taj"] },
        fingerprint: "fp-t2",
      },
      3
    ),
    makeSpan({ id: "r-b1", type: "node", name: "fetch_flights", fingerprint: "fp-n1" }, 1),
    makeSpan(
      {
        id: "r-b1-t",
        parent_id: "r-b1",
        type: "tool",
        name: "search",
        input: { kind: "flight" },
        output: { items: ["UK"] },
        fingerprint: "fp-t1",
      },
      4
    ),
  ];

  const { rows, summary } = compareRuns(left, right);
  assert.equal(summary.unchanged, 3);
  assert.equal(summary.changed, 1);

  const flightToolRow = rows.find((r) => r.left?.id === "l-b1-t")!;
  assert.equal(flightToolRow.right?.id, "r-b1-t");
  assert.equal(flightToolRow.depth, 1);
  assert.equal(flightToolRow.kind, "changed");
  assert.equal(flightToolRow.outputDiffs.diffs[0].path, "$.items[0]");
});

test("does not pair unmatched tool calls across an LLM turn boundary", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l1", type: "llm", name: "chat", fingerprint: "fp-llm-1" }, 0),
    makeSpan({ id: "l2", type: "tool", name: "search", input: { q: "old" }, fingerprint: "fp-old" }, 10),
    makeSpan({ id: "l3", type: "llm", name: "chat", fingerprint: "fp-llm-2" }, 20),
  ];

  const right: SpanOut[] = [
    makeSpan({ id: "r1", type: "llm", name: "chat", fingerprint: "fp-llm-1" }, 0),
    makeSpan({ id: "r3", type: "llm", name: "chat", fingerprint: "fp-llm-2" }, 10),
    makeSpan({ id: "r4", type: "tool", name: "search", input: { q: "new" }, fingerprint: "fp-new" }, 20),
  ];

  const { rows, summary } = compareRuns(left, right);
  assert.equal(summary.unchanged, 2);
  assert.equal(summary.removed, 1);
  assert.equal(summary.added, 1);
  assert.equal(summary.changed, 0);
  assert.deepEqual(
    rows.map((r) => [r.kind, r.left?.id ?? null, r.right?.id ?? null]),
    [
      ["unchanged", "l1", "r1"],
      ["removed", "l2", null],
      ["unchanged", "l3", "r3"],
      ["added", null, "r4"],
    ]
  );
});

test("repeated identical fingerprints prefer the anchor-consistent occurrence", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l-early", type: "tool", name: "ping", fingerprint: "fp-ping" }, 0),
    makeSpan({ id: "l-llm", type: "llm", name: "chat", fingerprint: "fp-llm" }, 10),
    makeSpan({ id: "l-late", type: "tool", name: "ping", fingerprint: "fp-ping" }, 20),
  ];

  const right: SpanOut[] = [
    makeSpan({ id: "r-llm", type: "llm", name: "chat", fingerprint: "fp-llm" }, 0),
    makeSpan({ id: "r-late", type: "tool", name: "ping", fingerprint: "fp-ping" }, 10),
  ];

  const { rows } = compareRuns(left, right);
  assert.deepEqual(
    rows.map((r) => [r.kind, r.left?.id ?? null, r.right?.id ?? null]),
    [
      ["removed", "l-early", null],
      ["unchanged", "l-llm", "r-llm"],
      ["unchanged", "l-late", "r-late"],
    ]
  );
});

test("detects error changes and falls back to canonical input when fingerprint is null", () => {
  const left: SpanOut[] = [
    makeSpan({
      id: "l1",
      type: "tool",
      name: "book",
      input: { flight: "6E-201", seats: 1 },
      output: { ref: "ABC" },
      error: null,
      fingerprint: null,
    }),
  ];
  const right: SpanOut[] = [
    makeSpan({
      id: "r1",
      type: "tool",
      name: "book",
      input: { seats: 1, flight: "6E-201" },
      output: null,
      error: { type: "ScopeViolation", message: "max_spend exceeded" },
      fingerprint: null,
    }),
  ];

  const { rows, summary } = compareRuns(left, right);
  assert.equal(summary.changed, 1);
  assert.equal(rows[0].inputChanged, false);
  assert.equal(rows[0].outputChanged, true);
  assert.equal(rows[0].errorChanged, true);
});

test("removed parent emits its entire child subtree as removed", () => {
  const left: SpanOut[] = [
    makeSpan({ id: "l-n", type: "node", name: "cleanup", fingerprint: "fp-cleanup" }, 0),
    makeSpan({ id: "l-c", parent_id: "l-n", type: "tool", name: "delete_tmp", fingerprint: "fp-del" }, 5),
  ];

  const { rows, summary } = compareRuns(left, []);
  assert.equal(summary.removed, 2);
  assert.deepEqual(
    rows.map((r) => ({ id: r.left?.id, depth: r.depth, kind: r.kind })),
    [
      { id: "l-n", depth: 0, kind: "removed" },
      { id: "l-c", depth: 1, kind: "removed" },
    ]
  );
});

test("deepEqual and diffValues handle nested objects, arrays, and truncation", () => {
  assert.equal(deepEqual({ a: 1, b: [2, { c: 3 }] }, { b: [2, { c: 3 }], a: 1 }), true);
  assert.equal(deepEqual({ a: 1 }, { a: 2 }), false);

  const res = diffValues(
    { status: "ok", items: ["a", "b"], extra: true },
    { status: "fail", items: ["a", "c", "d"] }
  );
  assert.equal(res.truncated, false);
  assert.deepEqual(res.diffs, [
    { path: "$.extra", kind: "removed", left: true },
    { path: "$.items[1]", kind: "changed", left: "b", right: "c" },
    { path: "$.items[2]", kind: "added", right: "d" },
    { path: "$.status", kind: "changed", left: "ok", right: "fail" },
  ]);

  const capped = diffValues({ a: 1, b: 2, c: 3 }, { a: 10, b: 20, c: 30 }, 2);
  assert.equal(capped.diffs.length, 2);
  assert.equal(capped.truncated, true);
});

test("buildCompareHref builds canonical shareable URLs", () => {
  assert.equal(buildCompareHref({}), "/runs/compare");
  assert.equal(buildCompareHref({ left: "r1" }), "/runs/compare?left=r1");
  assert.equal(
    buildCompareHref({ left: "r1", right: "r2", onlyDiffs: true }),
    "/runs/compare?left=r1&right=r2&diff=1"
  );
});
