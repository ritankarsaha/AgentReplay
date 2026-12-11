import { ArrowLeft, GitCompare } from "lucide-react";
import Link from "next/link";
import { notFound } from "next/navigation";

import { DiagnosisCard } from "@/components/diagnosis-card";
import { GenerateTestCard } from "@/components/generate-test-card";
import { HaltedBanner } from "@/components/halted-banner";
import { PromoteCaseCard } from "@/components/promote-case-card";
import { RunHeader } from "@/components/run-header";
import { RunSpansSection } from "@/components/run-spans-section";
import { getRun, getRunSpansPage } from "@/lib/api";
import { getIncidents } from "@/lib/control-plane";
import { requireProjectScope } from "@/lib/viewer";
import { buildCompareHref } from "@/lib/run-compare";

export default async function RunDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  const scope = await requireProjectScope();
  const run = await getRun(scope, id, { includeSpans: false });

  if (!run) notFound();

  const [spansPage, incident] = await Promise.all([
    getRunSpansPage(scope, run.id, { limit: 200, includeTotal: true }),
    run.status === "halted" ? getIncidents(scope, { runId: run.id, limit: 1 }).then((list) => list[0] ?? null) : Promise.resolve(null),
  ]);
  const culpritSpanId = run.diagnosis?.culprit_span_id ?? run.root_span_id;

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 px-6 py-10">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link
          href="/"
          className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground"
        >
          <ArrowLeft className="size-3.5" />
          Runs
        </Link>
        <Link
          href={buildCompareHref({ left: run.id })}
          className="inline-flex items-center gap-1.5 rounded-md border border-border px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          <GitCompare className="size-3.5" />
          Compare with…
        </Link>
      </div>
      <RunHeader run={run} />
      {run.status === "halted" && <HaltedBanner spans={spansPage.items} incident={incident} />}
      {run.status === "failure" && <DiagnosisCard run={run} />}
      {run.status === "failure" && <GenerateTestCard runId={run.id} />}
      {run.status === "failure" && <PromoteCaseCard runId={run.id} />}
      <RunSpansSection
        runId={run.id}
        initialItems={spansPage.items}
        initialNextCursor={spansPage.next_cursor}
        totalCount={spansPage.total_count}
        culpritSpanId={culpritSpanId}
      />
    </main>
  );
}
