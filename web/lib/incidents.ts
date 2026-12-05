export const INCIDENT_STATUSES = ["open", "resolved"] as const;

export type IncidentStatusFilter = (typeof INCIDENT_STATUSES)[number];

export interface IncidentFilter {
  status?: IncidentStatusFilter;
  agentId?: string;
}

function firstParam(value: string | string[] | undefined): string | undefined {
  const raw = Array.isArray(value) ? value[0] : value;
  const trimmed = raw?.trim();
  return trimmed ? trimmed : undefined;
}

/** Parse URL search params for `/incidents` into validated filter values. */
export function parseIncidentFilter(
  raw: Record<string, string | string[] | undefined>
): IncidentFilter {
  const rawStatus = firstParam(raw.status)?.toLowerCase();
  const status =
    rawStatus === "open" || rawStatus === "resolved" ? rawStatus : undefined;
  const agentId = firstParam(raw.agent ?? raw.agent_id);
  return { status, agentId };
}

/** Build the canonical `/incidents` URL preserving any active filters. */
export function buildIncidentsHref(filter: IncidentFilter): string {
  const params = new URLSearchParams();
  if (filter.status) params.set("status", filter.status);
  if (filter.agentId) params.set("agent", filter.agentId);
  const query = params.toString();
  return query ? `/incidents?${query}` : "/incidents";
}

export function hasActiveIncidentFilter(filter: IncidentFilter): boolean {
  return Boolean(filter.status || filter.agentId);
}

/** Map parsed URL filters into arguments for `getIncidents()`. */
export function toIncidentQuery(
  filter: IncidentFilter,
  limit = 100
): { agentId?: string; status?: string; limit: number } {
  const query: { agentId?: string; status?: string; limit: number } = { limit };
  if (filter.agentId) query.agentId = filter.agentId;
  if (filter.status) query.status = filter.status;
  return query;
}

/** Return clear copy for empty incident lists, distinguishing unfiltered vs filtered states. */
export function describeEmptyIncidents(
  filter: IncidentFilter,
  agentName?: string
): { title: string; description: string } {
  if (!hasActiveIncidentFilter(filter)) {
    return {
      title: "No incidents",
      description: "Runs halted by the scope guard or spend gate will appear here.",
    };
  }
  const agentLabel = agentName ?? filter.agentId;
  if (filter.status && agentLabel) {
    return {
      title: "No matching incidents",
      description: `No ${filter.status} incidents for ${agentLabel}.`,
    };
  }
  if (filter.status) {
    return {
      title: "No matching incidents",
      description: `No ${filter.status} incidents found.`,
    };
  }
  return {
    title: "No matching incidents",
    description: `No incidents for ${agentLabel}.`,
  };
}
