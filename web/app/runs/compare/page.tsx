import { ArrowLeft, GitCompare } from "lucide-react";
import Link from "next/link";

import { ComparePicker } from "@/components/compare-picker";
import { CompareView } from "@/components/compare-view";
import { EmptyState } from "@/components/empty-state";
import { getRun, getRuns, type RunOut } from "@/lib/api";
import { buildCompareHref, compareRuns } from "@/lib/run-compare";
import { requireProjectScope } from "@/lib/viewer";

function firstParam(value: string | string[] | undefined): string | undefined {
  const raw = Array.isArray(value) ? value[0] : value;
  const trimmed = raw?.trim();
  return trimmed ? trimmed : undefined;
}

export default async function CompareRunsPage({
  searchParams,
}: {
  searchParams: Promise<{
    left?: string | string[];
    right?: string | string[];
    a?: string | string[];
    b?: string | string[];
    diff?: string | string[];
  }>;
}) {
  const sp = await searchParams;
  const leftId = firstParam(sp.left) ?? firstParam(sp.a);
  const rightId = firstParam(sp.right) ?? firstParam(sp.b);
  const onlyDiffs = firstParam(sp.diff) === "1" || firstParam(sp.diff) === "true";

  const scope = await requireProjectScope();

  const [recentRuns, leftRun, rightRun] = await Promise.all([
    getRuns(scope, 100),
    leftId ? getRun(scope, leftId) : Promise.resolve(null),
    rightId ? (rightId === leftId ? null : getRun(scope, rightId)) : Promise.resolve(null),
  ]);
  const resolvedRight = rightId && rightId === leftId ? leftRun : rightRun;

  // Include fetched runs if they are older than the latest 100 returned by getRuns.
  const pickerRuns: RunOut[] = [...recentRuns];
  const knownIds = new Set(pickerRuns.map((r) => r.id));
  if (leftRun && !knownIds.has(leftRun.id)) {
    pickerRuns.unshift(leftRun);
    knownIds.add(leftRun.id);
  }
  if (resolvedRight && !knownIds.has(resolvedRight.id)) {
    pickerRuns.unshift(resolvedRight);
  }

  const missingIds: string[] = [];
  if (leftId && !leftRun) missingIds.push(leftId);
  if (rightId && rightId !== leftId && !resolvedRight) missingIds.push(rightId);

  const comparison =
    leftRun && resolvedRight ? compareRuns(leftRun.spans, resolvedRight.spans) : null;

  const latestBad = recentRuns.find((r) => r.status !== "ok");
  const latestOk = recentRuns.find((r) => r.status === "ok");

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

      <div>
        <h1 className="flex items-center gap-2 text-lg font-semibold">
          <GitCompare className="size-5 text-muted-foreground" />
          Compare runs
        </h1>
        <p className="text-sm text-muted-foreground">
          Diff two runs side by side — spans align by fingerprint and sequence across recordings,
          replays, and parallel tool calls.
        </p>
      </div>

      <ComparePicker
        runs={pickerRuns}
        leftId={leftId}
        rightId={rightId}
        onlyDiffs={onlyDiffs}
      />

      {missingIds.length > 0 && (
        <div className="rounded-md border border-status-failure/40 bg-status-failure/10 px-4 py-3 text-xs text-status-failure">
          {missingIds.map((id) => (
            <p key={id} className="font-mono">
              Run not found in this project: {id}
            </p>
          ))}
        </div>
      )}

      {comparison && leftRun && resolvedRight ? (
        <CompareView
          leftRun={leftRun}
          rightRun={resolvedRight}
          comparison={comparison}
          initialOnlyDiffs={onlyDiffs}
        />
      ) : (
        missingIds.length === 0 && (
          <div className="flex flex-col gap-3">
            <EmptyState
              title="Select two runs to compare"
              description="Choose a baseline run (A) and a comparison run (B) above, or open Compare from any run detail page."
            />
            {recentRuns.length >= 2 && (
              <div className="flex flex-wrap items-center justify-center gap-2 text-xs">
                <span className="text-muted-foreground">Quick compare:</span>
                <Link
                  href={buildCompareHref({ left: recentRuns[1].id, right: recentRuns[0].id })}
                  className="rounded-md border border-border px-2.5 py-1 font-mono text-foreground hover:bg-muted"
                >
                  {recentRuns[1].id.slice(0, 8)} vs {recentRuns[0].id.slice(0, 8)} (latest 2)
                </Link>
                {latestOk && latestBad && (
                  <Link
                    href={buildCompareHref({ left: latestOk.id, right: latestBad.id })}
                    className="rounded-md border border-border px-2.5 py-1 font-mono text-foreground hover:bg-muted"
                  >
                    {latestOk.id.slice(0, 8)} (ok) vs {latestBad.id.slice(0, 8)} ({latestBad.status})
                  </Link>
                )}
              </div>
            )}
          </div>
        )
      )}
    </main>
  );
}
