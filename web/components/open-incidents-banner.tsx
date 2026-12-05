import { BellRing } from "lucide-react";
import Link from "next/link";

import { AutoRefresh } from "@/components/auto-refresh";
import { getOpenIncidentSummary, type IncidentSummaryOut } from "@/lib/control-plane";
import { formatOpenIncidentsBanner } from "@/lib/open-incidents";
import { getOptionalScope } from "@/lib/viewer";

const POLL_MS = 8000;

export async function OpenIncidentsBanner() {
  const scope = await getOptionalScope();
  if (!scope) return null;

  let summary: IncidentSummaryOut = { open_count: 0, latest_open_id: null };
  try {
    summary = await getOpenIncidentSummary(scope);
  } catch (err) {
    console.error("[banner] failed to load incident summary:", err);
  }

  const banner = formatOpenIncidentsBanner(summary);

  return (
    <>
      <AutoRefresh intervalMs={POLL_MS} />
      {banner && (
        <div role="alert" className="border-b border-status-failure/40 bg-status-failure/10">
          <div className="mx-auto flex w-full max-w-6xl items-center gap-3 px-6 py-2 text-sm text-status-failure">
            <BellRing aria-hidden="true" className="size-4 shrink-0 animate-pulse" />
            <span className="font-medium">{banner.label}</span>
            <Link href={banner.href} className="ml-auto font-medium underline-offset-4 hover:underline">
              Review
            </Link>
          </div>
        </div>
      )}
    </>
  );
}
