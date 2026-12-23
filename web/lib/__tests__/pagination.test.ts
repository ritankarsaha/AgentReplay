import assert from "node:assert/strict";
import test from "node:test";

import { formatCountLabel, mergeUniqueById, parseLimit } from "../pagination.ts";

test("parseLimit clamps invalid and out-of-range values", () => {
  assert.equal(parseLimit(null), 50);
  assert.equal(parseLimit("abc"), 50);
  assert.equal(parseLimit("0"), 50);
  assert.equal(parseLimit("-5"), 50);
  assert.equal(parseLimit("25"), 25);
  assert.equal(parseLimit("999"), 200);
  assert.equal(parseLimit("999", 50, 500), 500);
});

test("mergeUniqueById appends without duplicating overlapping items", () => {
  const existing = [{ id: "a", v: 1 }, { id: "b", v: 2 }];
  const incoming = [{ id: "b", v: 99 }, { id: "c", v: 3 }];
  assert.deepEqual(mergeUniqueById(existing, incoming), [
    { id: "a", v: 1 },
    { id: "b", v: 2 },
    { id: "c", v: 3 },
  ]);
});

test("formatCountLabel clarifies loaded vs total counts", () => {
  assert.equal(formatCountLabel(0, 0, "run"), "0 runs");
  assert.equal(formatCountLabel(1, 1, "run"), "1 run");
  assert.equal(formatCountLabel(50, 1240, "run"), "Showing 50 of 1,240 runs");
  assert.equal(formatCountLabel(50, 50, "run"), "50 runs");
  assert.equal(formatCountLabel(25, null, "span"), "25 spans");
});
