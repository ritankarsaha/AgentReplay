import assert from "node:assert/strict";
import test from "node:test";

import type { ModelRunOut } from "../control-plane.ts";
import {
  diffWords,
  findMajorityOutput,
  modelRunResponse,
  structuralDiff,
} from "../model-run-comparison.ts";

function modelRun(
  id: string,
  output: unknown,
  verdict: string | null = "correct"
): ModelRunOut {
  return {
    id,
    source_run_id: "run-1",
    span_id: "span-1",
    model: `model-${id}`,
    output,
    verdict,
    cost_usd: 0.01,
    created_at: null,
  };
}

test("model responses omit run metadata but preserve result fields", () => {
  assert.deepEqual(
    modelRunResponse(modelRun("1", {
      model: "model-a",
      trial: 1,
      verdict: "correct",
      flight: "XY-12",
      reason: "matches the request",
    })),
    { flight: "XY-12", reason: "matches the request" }
  );
});

test("majority uses the selected flight and ignores errored or missing outputs", () => {
  const majority = findMajorityOutput([
    modelRun("1", { flight: "XY-12", reason: "first" }),
    modelRun("2", { flight: "XY-12", reason: "second" }),
    modelRun("3", { flight: "XY-99" }),
    modelRun("4", { flight: { error: "timeout" } }, "error"),
    modelRun("5", null),
  ]);

  assert.deepEqual(majority, {
    value: { flight: "XY-12", reason: "first" },
    votes: 2,
    total: 3,
  });
});

test("a plurality or tie is not reported as a majority", () => {
  assert.equal(findMajorityOutput([
    modelRun("1", { choice: "a" }),
    modelRun("2", { choice: "b" }),
    modelRun("3", { choice: "c" }),
  ]), null);
});

test("stored errors are not counted as usable model output", () => {
  assert.deepEqual(findMajorityOutput([
    modelRun("1", { flight: "XY-12" }),
    modelRun("2", { flight: "XY-12", error: "timeout" }),
  ]), { value: { flight: "XY-12" }, votes: 1, total: 1 });
});

test("structural differences identify nested changes and missing keys", () => {
  assert.deepEqual(
    structuralDiff(
      { chosen: { flight: "XY-12" }, note: "old" },
      { chosen: { flight: "XY-99" }, added: true }
    ).changes,
    [
      { path: "$.chosen.flight", before: "XY-12", after: "XY-99" },
      { path: "$.note", before: "old", after: undefined },
      { path: "$.added", before: undefined, after: true },
    ]
  );
});

test("word diff marks removed and added words while retaining shared words", () => {
  assert.deepEqual(diffWords("choose the morning flight", "choose the evening flight"), [
    { text: "choose the ", kind: "same" },
    { text: "morning", kind: "removed" },
    { text: "evening", kind: "added" },
    { text: " flight", kind: "same" },
  ]);
});
