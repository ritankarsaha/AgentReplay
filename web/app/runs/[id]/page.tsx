import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { notFound } from "next/navigation";

import { DiagnosisCard } from "@/components/diagnosis-card";
import { GenerateTestCard } from "@/components/generate-test-card";
import { HaltedBanner } from "@/components/halted-banner";
import { PromoteCaseCard } from "@/components/promote-case-card";
import { RunHeader } from "@/components/run-header";
import { RunStats } from "@/components/run-stats";
import { SpanTimeline } from "@/components/span-timeline";
import { getGitHubStatus, getRun, getRunPullRequest } from "@/lib/api";
import { getIncidents } from "@/lib/control-plane";
import { requireProjectScope } from "@/lib/viewer";
import { buildSpanTree } from "@/lib/span-tree";

export default async function RunDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  const scope = await requireProjectScope();
  const run = await getRun(scope, id);

  if (!run) notFound();

  const incident =
    run.status === "halted" ? ((await getIncidents(scope, { runId: run.id, limit: 1 }))[0] ?? null) : null;
  const tree = buildSpanTree(run.spans);
  const culpritSpanId = run.diagnosis?.culprit_span_id ?? run.root_span_id;

  let githubReady = false;
  let configuredRepo: string | null = null;
  let existingPr = null;
  if (run.status === "failure" || run.status === "halted") {
    try {
      const [ghStatus, pr] = await Promise.all([
        getGitHubStatus(scope),
        getRunPullRequest(scope, run.id),
      ]);
      configuredRepo = ghStatus.config.repository_full_name;
      githubReady = Boolean(
        ghStatus.installation &&
          ghStatus.installation.status === "active" &&
          ghStatus.installation.has_required_permissions &&
          configuredRepo
      );
      existingPr = pr;
    } catch {
      githubReady = false;
    }
  }

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 px-6 py-10">
      <div>
        <Link
          href="/"
          className="inline-flex items-center gap-1.5 text-sm text-muted-foreground hover:text-foreground"
        >
          <ArrowLeft className="size-3.5" />
          Runs
        </Link>
      </div>
      <RunHeader run={run} />
      {run.status === "halted" && <HaltedBanner spans={run.spans} incident={incident} />}
      {run.status === "failure" && <DiagnosisCard run={run} />}
      {run.status === "failure" && (
        <GenerateTestCard
          runId={run.id}
          classificationStatus={run.classification_status}
          githubReady={githubReady}
          configuredRepo={configuredRepo}
          existingPr={existingPr}
        />
      )}
      {run.status === "failure" && <PromoteCaseCard runId={run.id} />}
      <RunStats spans={run.spans} />
      <SpanTimeline nodes={tree} spans={run.spans} culpritSpanId={culpritSpanId} />
    </main>
  );
}
