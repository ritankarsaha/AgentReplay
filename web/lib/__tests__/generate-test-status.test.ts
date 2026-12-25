import assert from "node:assert/strict";
import test from "node:test";

import { statusAnnouncement } from "../generate-test-status.ts";

test("generate test status is announced while loading and on success", () => {
  assert.equal(statusAnnouncement("loading"), "Generating test…");
  assert.equal(statusAnnouncement("success"), "Test generated.");
});

test("idle and error stay quiet because the error box announces itself", () => {
  assert.equal(statusAnnouncement("idle"), "");
  assert.equal(statusAnnouncement("error"), "");
});
