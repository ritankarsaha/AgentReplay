import assert from "node:assert/strict";
import test from "node:test";

import {
  buildIncidentsHref,
  describeEmptyIncidents,
  hasActiveIncidentFilter,
  parseIncidentFilter,
  toIncidentQuery,
} from "../incidents.ts";

test("parseIncidentFilter extracts valid status and agent params", () => {
  assert.deepEqual(parseIncidentFilter({}), { status: undefined, agentId: undefined });
  assert.deepEqual(parseIncidentFilter({ status: "OPEN", agent: " agt_123 " }), {
    status: "open",
    agentId: "agt_123",
  });
  assert.deepEqual(parseIncidentFilter({ status: ["resolved", "open"], agent_id: "agt_456" }), {
    status: "resolved",
    agentId: "agt_456",
  });
});

test("parseIncidentFilter ignores unknown statuses and blank params", () => {
  assert.deepEqual(parseIncidentFilter({ status: "bogus", agent: "   " }), {
    status: undefined,
    agentId: undefined,
  });
  assert.deepEqual(parseIncidentFilter({ status: "all", agent: "" }), {
    status: undefined,
    agentId: undefined,
  });
});

test("buildIncidentsHref serializes active filters and omits empty ones", () => {
  assert.equal(buildIncidentsHref({}), "/incidents");
  assert.equal(buildIncidentsHref({ status: "open" }), "/incidents?status=open");
  assert.equal(buildIncidentsHref({ agentId: "agt_123" }), "/incidents?agent=agt_123");
  assert.equal(
    buildIncidentsHref({ status: "resolved", agentId: "agt_123" }),
    "/incidents?status=resolved&agent=agt_123"
  );
});

test("toIncidentQuery maps URL filters to getIncidents parameters", () => {
  assert.deepEqual(toIncidentQuery({}), { limit: 100 });
  assert.deepEqual(toIncidentQuery({ status: "open", agentId: "agt_1" }, 50), {
    limit: 50,
    status: "open",
    agentId: "agt_1",
  });
  assert.equal(hasActiveIncidentFilter({}), false);
  assert.equal(hasActiveIncidentFilter({ status: "open" }), true);
  assert.equal(hasActiveIncidentFilter({ agentId: "agt_1" }), true);
});

test("describeEmptyIncidents distinguishes unfiltered and filtered empty states", () => {
  assert.equal(describeEmptyIncidents({}).title, "No incidents");
  assert.deepEqual(describeEmptyIncidents({ status: "open" }), {
    title: "No matching incidents",
    description: "No open incidents found.",
  });
  assert.deepEqual(describeEmptyIncidents({ status: "resolved", agentId: "agt_1" }, "flight-bot"), {
    title: "No matching incidents",
    description: "No resolved incidents for flight-bot.",
  });
  assert.deepEqual(describeEmptyIncidents({ agentId: "agt_unknown" }), {
    title: "No matching incidents",
    description: "No incidents for agt_unknown.",
  });
});
