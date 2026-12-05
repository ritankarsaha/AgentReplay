import assert from "node:assert/strict";
import test from "node:test";

import type { SpanOut } from "../api.ts";
import { timelinePosition } from "../span-timing.ts";

const START = Date.UTC(2026, 0, 1, 12, 0, 0);
const TOTAL_MS = 1000;
const bounds = { startMs: START, totalMs: TOTAL_MS };

function makeSpan(name: string, offsetMs: number, durationMs: number): SpanOut {
  return {
    id: name,
    run_id: "run_1",
    parent_id: null,
    type: "checkpoint",
    name,
    input: {},
    output: null,
    error: null,
    started_at: new Date(START + offsetMs).toISOString(),
    duration_ms: durationMs,
    fingerprint: null,
  };
}

function assertInsideTrack(offsetPct: number, widthPct: number) {
  assert.ok(offsetPct >= 0, `offset ${offsetPct} is negative`);
  assert.ok(widthPct > 0, `width ${widthPct} is not positive`);
  assert.ok(
    offsetPct + widthPct <= 100,
    `bar ends at ${offsetPct + widthPct}% and overflows the 100% track`
  );
}

test("a zero-duration span at the end stays inside the track", () => {
  const final = makeSpan("final checkpoint", TOTAL_MS, 0);
  const { offsetPct, widthPct } = timelinePosition(final, bounds);

  assertInsideTrack(offsetPct, widthPct);
  assert.equal(offsetPct, 99.4);
  assert.equal(offsetPct + widthPct, 100);
});

test("a zero-duration span at the start stays inside the track", () => {
  const initial = makeSpan("initial checkpoint", 0, 0);
  const { offsetPct, widthPct } = timelinePosition(initial, bounds);

  assertInsideTrack(offsetPct, widthPct);
  assert.equal(offsetPct, 0);
  assert.equal(widthPct, 0.6);
});

test("a tiny span near the right edge is pulled inside the track", () => {
  const nearEnd = makeSpan("tiny final step", TOTAL_MS - 1, 1);
  const { offsetPct, widthPct } = timelinePosition(nearEnd, bounds);

  assertInsideTrack(offsetPct, widthPct);
});

test("ordinary spans keep their position and width", () => {
  const ordinary = makeSpan("ordinary step", 250, 250);
  const { offsetPct, widthPct } = timelinePosition(ordinary, bounds);

  assert.equal(offsetPct, 25);
  assert.equal(widthPct, 25);
});

test("a span that fills the run still covers the whole track", () => {
  const full = makeSpan("full run", 0, TOTAL_MS);
  const { offsetPct, widthPct } = timelinePosition(full, bounds);

  assert.equal(offsetPct, 0);
  assert.equal(widthPct, 100);
});
