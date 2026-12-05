import assert from "node:assert/strict";
import test from "node:test";

import { buildTrustChart, trustLabelIndices } from "../trust-chart.ts";

type Point = { score: number; band: string; computed_at: string | null };

function point(score: number, computed_at: string | null): Point {
  return { score, band: "standard", computed_at };
}

test("uneven intervals are spaced by time", () => {
  const history = [
    point(620, "2026-01-01T00:01:40Z"),
    point(610, "2026-01-01T00:00:01Z"),
    point(600, "2026-01-01T00:00:00Z"),
  ];
  const { points, ticks, timeScaled } = buildTrustChart(history);

  assert.equal(timeScaled, true);
  assert.deepEqual(points.map((p) => p.score), [600, 610, 620]);
  assert.equal(points[0].ratio, 0);
  assert.ok(Math.abs(points[1].ratio - 0.01) < 1e-9);
  assert.equal(points[2].ratio, 1);
  assert.ok(ticks.length <= 4);
});

test("duplicate timestamps fall back to index spacing", () => {
  const t = "2026-01-01T00:00:00Z";
  const { points, ticks, timeScaled } = buildTrustChart([
    point(620, t),
    point(610, t),
    point(600, t),
  ]);

  assert.equal(timeScaled, false);
  assert.deepEqual(points.map((p) => p.ratio), [0, 0.5, 1]);
  assert.equal(ticks.length, 0);
  assert.ok(points.every((p) => Number.isFinite(p.ratio)));
});

test("single snapshot sits in the middle with one tick", () => {
  const t = "2026-01-01T00:00:00Z";
  const { points, ticks } = buildTrustChart([point(600, t)]);

  assert.equal(points.length, 1);
  assert.equal(points[0].ratio, 0.5);
  assert.deepEqual(ticks, [{ ratio: 0.5, timestamp: t }]);
});

test("missing timestamps fall back to index spacing", () => {
  const { points, timeScaled } = buildTrustChart([
    point(620, "2026-01-01T00:01:40Z"),
    point(610, null),
    point(600, "2026-01-01T00:00:00Z"),
  ]);

  assert.equal(timeScaled, false);
  assert.deepEqual(points.map((p) => p.ratio), [0, 0.5, 1]);
});

test("empty history produces nothing", () => {
  assert.deepEqual(buildTrustChart([]), { points: [], ticks: [], timeScaled: false });
  assert.deepEqual(trustLabelIndices([]), []);
});

test("dense history thins labels", () => {
  const history = Array.from({ length: 50 }, (_, i) =>
    point(600 + i, new Date(Date.UTC(2026, 0, 1, 0, 0, i)).toISOString())
  ).reverse();
  const { points } = buildTrustChart(history);
  const labels = trustLabelIndices(points);

  assert.ok(labels.length < 15);
  assert.equal(labels[0], 0);
  assert.equal(labels.at(-1), points.length - 1);

  const gaps = labels
    .slice(1)
    .map((idx, i) => points[idx].ratio - points[labels[i]].ratio);
  assert.ok(gaps.every((gap) => gap >= 0.12 - 1e-9));
});

test("clustered timestamps keep axis ticks apart", () => {
  const base = Date.parse("2026-01-01T00:00:00Z");
  const clustered = Array.from({ length: 50 }, (_, i) =>
    point(600 + i, new Date(base + i * 10).toISOString())
  ).reverse();
  const history = [
    point(700, new Date(base + 7 * 24 * 3600 * 1000).toISOString()),
    ...clustered,
  ];
  const { ticks } = buildTrustChart(history);

  assert.ok(ticks.length <= 4);
  assert.equal(ticks[0].ratio, 0);
  assert.equal(ticks.at(-1)?.ratio, 1);

  const gaps = ticks.slice(1).map((t, i) => t.ratio - ticks[i].ratio);
  assert.ok(gaps.every((gap) => gap >= 0.3 - 1e-9));
});