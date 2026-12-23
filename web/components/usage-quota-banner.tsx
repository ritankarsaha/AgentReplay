import Link from "next/link";
import { AlertTriangle, CreditCard } from "lucide-react";

import { Card, CardContent } from "@/components/ui/card";
import type { UsageSummaryOut } from "@/lib/api";
import { formatQuotaRatio, quotaProgressPct, quotaTone } from "@/lib/quota";

function MeterBar({ label, pct, tone }: { label: string; pct: number; tone: "ok" | "warn" | "exceeded" }) {
  const barColor =
    tone === "exceeded"
      ? "bg-status-failure"
      : tone === "warn"
        ? "bg-status-divergence"
        : "bg-status-ok";
  return (
    <div className="flex flex-col gap-1">
      <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
        <div
          className={`h-full transition-all ${barColor}`}
          style={{ width: `${pct}%` }}
          aria-label={label}
        />
      </div>
    </div>
  );
}

export function UsageQuotaBanner({ usage }: { usage: UsageSummaryOut }) {
  if (!usage.metered) {
    return null;
  }

  const spansTone = quotaTone(usage.spans);
  const llmTone = quotaTone(usage.llm_calls);
  const hardStopped = usage.spans.exceeded || usage.llm_calls.exceeded;
  const warningText = usage.soft_warning;

  return (
    <div className="flex flex-col gap-3">
      {(hardStopped || warningText) && (
        <div
          role="alert"
          className={`flex flex-wrap items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5 text-xs ${
            hardStopped
              ? "border-status-failure/40 bg-status-failure/10 text-status-failure"
              : "border-status-divergence/40 bg-status-divergence/10 text-status-divergence"
          }`}
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="size-4 shrink-0" />
            <span>{warningText}</span>
          </div>
          <Link
            href="/billing"
            className="inline-flex items-center gap-1.5 rounded-md border border-current px-2.5 py-1 font-medium hover:opacity-80"
          >
            <CreditCard className="size-3.5" />
            Upgrade plan
          </Link>
        </div>
      )}

      <Card size="sm">
        <CardContent className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">Spans · {usage.period_month}</span>
              <span className="font-mono">{formatQuotaRatio(usage.spans)}</span>
            </div>
            <MeterBar
              label="Monthly span quota"
              pct={quotaProgressPct(usage.spans)}
              tone={spansTone}
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between text-xs">
              <span className="text-muted-foreground">Hosted LLM calls · {usage.period_month}</span>
              <span className="font-mono">{formatQuotaRatio(usage.llm_calls)}</span>
            </div>
            <MeterBar
              label="Monthly LLM call quota"
              pct={quotaProgressPct(usage.llm_calls)}
              tone={llmTone}
            />
          </div>

          <div className="flex items-center justify-between gap-2 text-xs">
            <div className="flex flex-col">
              <span className="text-muted-foreground">Plan</span>
              <span className="font-mono font-medium">
                {usage.plan_name} · {usage.seats.used} seat{usage.seats.used === 1 ? "" : "s"}
              </span>
            </div>
            <Link
              href="/billing"
              className="rounded-md border border-border px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
            >
              Billing &amp; quotas
            </Link>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
