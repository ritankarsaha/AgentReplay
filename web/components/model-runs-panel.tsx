import { JsonViewer } from "@/components/json-viewer";
import { Tag } from "@/components/ui/tag";
import type { SpanOut } from "@/lib/api";
import type { ModelRunOut } from "@/lib/control-plane";
import {
  diffWords,
  findMajorityOutput,
  modelRunError,
  modelRunResponse,
  structuralDiff,
} from "@/lib/model-run-comparison";

function printable(value: unknown): string {
  if (value === undefined) return "(missing)";
  const text = JSON.stringify(value);
  return text === undefined ? String(value) : text;
}

function WordDiff({ before, after }: { before: string; after: string }) {
  return (
    <span className="whitespace-pre-wrap break-words font-mono text-xs">
      {diffWords(before, after).map((segment, index) => {
        if (segment.kind === "removed") {
          return <del key={index} className="rounded bg-red-500/15 text-status-failure">{segment.text}</del>;
        }
        if (segment.kind === "added") {
          return <ins key={index} className="rounded bg-status-ok/15 text-status-ok no-underline">{segment.text}</ins>;
        }
        return <span key={index}>{segment.text}</span>;
      })}
    </span>
  );
}

function OutputDiff({
  label,
  baseline,
  output,
}: {
  label: string;
  baseline: unknown;
  output: unknown;
}) {
  const { changes, truncated } = structuralDiff(baseline, output);

  return (
    <section className="rounded-md border border-border bg-background/50 p-3">
      <h4 className="mb-2 text-xs font-medium text-muted-foreground">Compared with {label}</h4>
      {changes.length === 0 ? (
        <p className="text-xs text-muted-foreground">No output differences.</p>
      ) : (
        <div className="flex flex-col gap-2">
          {changes.map((change) => (
            <div key={change.path} className="grid gap-1 sm:grid-cols-[minmax(7rem,0.35fr)_minmax(0,1fr)]">
              <code className="break-all font-mono text-[11px] text-muted-foreground">{change.path}</code>
              {typeof change.before === "string" && typeof change.after === "string" ? (
                <WordDiff before={change.before} after={change.after} />
              ) : (
                <div className="grid gap-1 text-xs sm:grid-cols-2">
                  <div className="min-w-0">
                    <span className="block text-[10px] text-muted-foreground">{label}</span>
                    <code className="break-all font-mono text-status-failure">{printable(change.before)}</code>
                  </div>
                  <div className="min-w-0">
                    <span className="block text-[10px] text-muted-foreground">Model output</span>
                    <code className="break-all font-mono text-status-ok">{printable(change.after)}</code>
                  </div>
                </div>
              )}
            </div>
          ))}
          {truncated && <p className="text-[11px] text-muted-foreground">More differences omitted.</p>}
        </div>
      )}
    </section>
  );
}

function verdictTone(verdict: string | null, failed: boolean): "ok" | "bad" | "muted" {
  if (failed) return "bad";
  if (verdict === "correct") return "ok";
  if (verdict === "repeats_mistake" || verdict === "error") return "bad";
  return "muted";
}

function runTrial(run: ModelRunOut): string | null {
  if (run.output === null || typeof run.output !== "object" || Array.isArray(run.output)) return null;
  const trial = (run.output as Record<string, unknown>).trial;
  return typeof trial === "number" ? `trial ${trial}` : null;
}

export function ModelRunsPanel({
  span,
  modelRuns,
}: {
  span: SpanOut;
  modelRuns: ModelRunOut[];
}) {
  if (modelRuns.length === 0) return null;

  const majority = findMajorityOutput(modelRuns);
  return (
    <section className="flex flex-col gap-3 rounded-lg border border-border bg-card/60 p-3" aria-label="Model output comparisons">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold">Model output comparison</h3>
        <span className="text-xs text-muted-foreground">
          {modelRuns.length} stored model run{modelRuns.length === 1 ? "" : "s"}
        </span>
      </header>

      {majority ? (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <Tag tone="ok">Majority output</Tag>
          <span>{majority.votes} of {majority.total} usable runs agree.</span>
          <JsonViewer data={majority.value} label="Majority response" />
        </div>
      ) : (
        <p className="text-xs text-muted-foreground">
          No majority output was recorded among the usable model runs.
        </p>
      )}

      <div className="grid gap-3">
        {modelRuns.map((run) => {
          const error = modelRunError(run);
          const response = modelRunResponse(run);
          const hasOutput = run.output !== null && run.output !== undefined;
          const failed = run.verdict === "error" || error !== null;
          const canCompare = hasOutput && !failed;
          const verdict = run.verdict?.replaceAll("_", " ") ?? "no verdict recorded";
          const trial = runTrial(run);

          return (
            <article key={run.id} className="flex min-w-0 flex-col gap-2 rounded-md border border-border p-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs font-medium">{run.model}</span>
                {trial && <span className="text-[11px] text-muted-foreground">{trial}</span>}
                <Tag tone={verdictTone(run.verdict, failed)}>{verdict}</Tag>
                <span className="ml-auto font-mono text-xs text-muted-foreground">
                  {run.cost_usd == null ? "cost unavailable" : `$${run.cost_usd.toFixed(4)}`}
                </span>
              </div>

              {failed && (
                <p className="text-xs text-status-failure">
                  {error ?? "This model run failed; no error details were recorded."}
                </p>
              )}
              {!hasOutput && (
                <p className="text-xs text-status-divergence">No output was recorded for this model run.</p>
              )}
              {hasOutput && (
                <JsonViewer
                  data={failed ? run.output : response}
                  label={failed ? "Failed run details" : "Model response"}
                />
              )}
              {!run.verdict && (
                <p className="text-xs text-muted-foreground">No verdict was recorded for this model run.</p>
              )}
              {run.cost_usd == null && (
                <p className="text-[11px] text-muted-foreground">Cost was not recorded.</p>
              )}

              {canCompare && span.output != null && (
                <OutputDiff label="original span output" baseline={span.output} output={response} />
              )}
              {canCompare && span.output == null && (
                <p className="text-xs text-muted-foreground">No original span output was recorded to compare.</p>
              )}
              {canCompare && majority && (
                <OutputDiff label="majority output" baseline={majority.value} output={response} />
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}
