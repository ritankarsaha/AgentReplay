import { test } from "node:test";
import assert from "node:assert/strict";

import { screenshotView } from "../screenshot-view.ts";

test("no overlay while the screenshot is still loading", () => {
  const v = screenshotView(undefined);
  assert.equal(v.showOverlay, false);
  assert.equal(v.showUnavailable, false);
  assert.equal(v.showImage, true);
});

test("failed load shows unavailable state and never the overlay", () => {
  const v = screenshotView("error");
  assert.equal(v.showOverlay, false);
  assert.equal(v.showUnavailable, true);
  assert.equal(v.showImage, false);
});

test("successful load shows the image with its overlay", () => {
  const v = screenshotView("loaded");
  assert.equal(v.showOverlay, true);
  assert.equal(v.showUnavailable, false);
  assert.equal(v.showImage, true);
});
