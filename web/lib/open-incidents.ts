import type { IncidentSummaryOut } from "./control-plane";

export interface OpenIncidentsBannerState {
  count: number;
  label: string;
  href: string;
}

/**
 * Derive the open-incidents alert banner copy and target link from the
 * backend summary so counts above 100 are never truncated by list limits.
 */
export function formatOpenIncidentsBanner(
  summary: IncidentSummaryOut
): OpenIncidentsBannerState | null {
  const count = Number.isFinite(summary.open_count)
    ? Math.max(0, Math.trunc(summary.open_count))
    : 0;
  if (count <= 0) return null;

  const label =
    count === 1
      ? "1 open incident: an agent was halted."
      : `${count} open incidents: an agent was halted.`;
  const href =
    count === 1 && summary.latest_open_id
      ? `/incidents/${encodeURIComponent(summary.latest_open_id)}`
      : "/incidents";

  return { count, label, href };
}
