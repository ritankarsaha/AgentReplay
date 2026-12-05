import assert from "node:assert/strict";
import test from "node:test";

import { formatOpenIncidentsBanner } from "../open-incidents.ts";

test("returns null when there are no open incidents or count is invalid", () => {
  assert.equal(formatOpenIncidentsBanner({ open_count: 0, latest_open_id: null }), null);
  assert.equal(formatOpenIncidentsBanner({ open_count: -3, latest_open_id: "inc-1" }), null);
  assert.equal(formatOpenIncidentsBanner({ open_count: Number.NaN, latest_open_id: null }), null);
});

test("formats singular open incident and links directly to that incident", () => {
  assert.deepEqual(
    formatOpenIncidentsBanner({ open_count: 1, latest_open_id: "inc/1" }),
    {
      count: 1,
      label: "1 open incident: an agent was halted.",
      href: "/incidents/inc%2F1",
    }
  );
  assert.deepEqual(
    formatOpenIncidentsBanner({ open_count: 1, latest_open_id: null }),
    {
      count: 1,
      label: "1 open incident: an agent was halted.",
      href: "/incidents",
    }
  );
});

test("displays exact open-incident counts beyond 100 and links to the incidents list", () => {
  assert.deepEqual(
    formatOpenIncidentsBanner({ open_count: 2, latest_open_id: "inc-2" }),
    {
      count: 2,
      label: "2 open incidents: an agent was halted.",
      href: "/incidents",
    }
  );
  assert.deepEqual(
    formatOpenIncidentsBanner({ open_count: 205, latest_open_id: "inc-205" }),
    {
      count: 205,
      label: "205 open incidents: an agent was halted.",
      href: "/incidents",
    }
  );
});
