import type { QuotaMetricOut } from "./api";

export type QuotaTone = "ok" | "warn" | "exceeded";

export function quotaTone(metric: QuotaMetricOut): QuotaTone {
  if (metric.exceeded) return "exceeded";
  if (metric.warning) return "warn";
  return "ok";
}

export function quotaProgressPct(metric: QuotaMetricOut): number {
  if (metric.limit === null || metric.limit <= 0) return 0;
  return Math.min(100, Math.max(0, Math.round((metric.used / metric.limit) * 100)));
}

export function formatQuotaRatio(metric: QuotaMetricOut): string {
  if (metric.limit === null) return `${metric.used.toLocaleString("en-US")} (unlimited)`;
  return `${metric.used.toLocaleString("en-US")} / ${metric.limit.toLocaleString("en-US")}`;
}

export function billingStatusLabel(status: string): string {
  switch (status) {
    case "active":
      return "Active";
    case "trialing":
      return "Trial";
    case "past_due":
      return "Past due";
    case "canceled":
      return "Canceled";
    case "self_hosted":
      return "Self-hosted";
    default:
      return status;
  }
}
