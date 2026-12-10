import assert from "node:assert/strict";
import test from "node:test";

import {
  canGenerateTest,
  entrypointDescribedBy,
  errorAlertMessage,
  requestStatusAnnouncement,
} from "../generate-test.ts";

const SAMPLE_RESULT = {
  fixture_filename: "tests/fixtures/run_1.json",
  test_filename: "tests/test_run_1.py",
};

test("entrypointDescribedBy always links format guidance and prepends error id on error", () => {
  assert.equal(entrypointDescribedBy("hint-id", "err-id", false), "hint-id");
  assert.equal(entrypointDescribedBy("hint-id", "err-id", true), "err-id hint-id");
});

test("canGenerateTest enforces non-empty entrypoint and blocks concurrent loading, while allowing retries", () => {
  assert.equal(canGenerateTest("", "idle"), false);
  assert.equal(canGenerateTest("   \t\n ", "idle"), false);
  assert.equal(canGenerateTest("examples.demo:main", "idle"), true);
  assert.equal(canGenerateTest("examples.demo:main", "loading"), false);
  assert.equal(canGenerateTest("examples.demo:main", "error"), true);
  assert.equal(canGenerateTest("examples.demo:main", "success"), true);
});

test("requestStatusAnnouncement announces loading and completion and clears for idle or error", () => {
  assert.equal(requestStatusAnnouncement("idle", null), "");
  assert.equal(requestStatusAnnouncement("loading", null), "Generating test…");
  assert.equal(
    requestStatusAnnouncement("success", SAMPLE_RESULT),
    "Generated tests/test_run_1.py and tests/fixtures/run_1.json."
  );
  assert.equal(requestStatusAnnouncement("error", SAMPLE_RESULT), "");
});

test("retry transitions reset and re-emit live announcements on repeated failures and regenerations", () => {
  // First attempt fails -> retry starts (clears alert, announces loading) -> retry fails with same message.
  assert.equal(errorAlertMessage("error", "request failed (500)"), "request failed (500)");
  assert.equal(errorAlertMessage("loading", null), "");
  assert.equal(requestStatusAnnouncement("loading", null), "Generating test…");
  assert.equal(errorAlertMessage("error", "request failed (500)"), "request failed (500)");
  assert.equal(requestStatusAnnouncement("error", null), "");

  // Retry succeeds -> regenerates again -> polite region changes through loading back to completion.
  assert.equal(
    requestStatusAnnouncement("success", SAMPLE_RESULT),
    "Generated tests/test_run_1.py and tests/fixtures/run_1.json."
  );
  assert.equal(requestStatusAnnouncement("loading", SAMPLE_RESULT), "Generating test…");
  assert.equal(
    requestStatusAnnouncement("success", SAMPLE_RESULT),
    "Generated tests/test_run_1.py and tests/fixtures/run_1.json."
  );
});
