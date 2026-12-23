import assert from "node:assert/strict";
import test from "node:test";

import {
  billingStatusLabel,
  formatQuotaRatio,
  quotaProgressPct,
  quotaTone,
} from "../quota.ts";

test("quotaTone classifies ok, soft warning, and hard exceeded", () => {
  assert.equal(
    quotaTone({
      used: 1000,
      limit: 5000,
      remaining: 4000,
      pct: 20,
      warning: null,
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    "ok"
  );
  assert.equal(
    quotaTone({
      used: 4200,
      limit: 5000,
      remaining: 800,
      pct: 84,
      warning: "Approaching limit",
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    "warn"
  );
  assert.equal(
    quotaTone({
      used: 5001,
      limit: 5000,
      remaining: 0,
      pct: 100.1,
      warning: "Limit reached",
      exceeded: true,
      overage: 1,
      billed: 0,
    }),
    "exceeded"
  );
});

test("quotaProgressPct clamps between 0 and 100", () => {
  assert.equal(
    quotaProgressPct({
      used: 2500,
      limit: 5000,
      remaining: 2500,
      pct: 50,
      warning: null,
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    50
  );
  assert.equal(
    quotaProgressPct({
      used: 9000,
      limit: 5000,
      remaining: 0,
      pct: 180,
      warning: null,
      exceeded: false,
      overage: 4000,
      billed: 0,
    }),
    100
  );
  assert.equal(
    quotaProgressPct({
      used: 10,
      limit: null,
      remaining: null,
      pct: 0,
      warning: null,
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    0
  );
});

test("formatQuotaRatio and billingStatusLabel", () => {
  assert.equal(
    formatQuotaRatio({
      used: 4200,
      limit: 5000,
      remaining: 800,
      pct: 84,
      warning: null,
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    "4,200 / 5,000"
  );
  assert.equal(
    formatQuotaRatio({
      used: 42,
      limit: null,
      remaining: null,
      pct: 0,
      warning: null,
      exceeded: false,
      overage: 0,
      billed: 0,
    }),
    "42 (unlimited)"
  );
  assert.equal(billingStatusLabel("past_due"), "Past due");
  assert.equal(billingStatusLabel("self_hosted"), "Self-hosted");
});
