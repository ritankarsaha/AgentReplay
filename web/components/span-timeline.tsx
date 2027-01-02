import { EmptyState } from "@/components/empty-state";
import { SpanRow } from "@/components/span-row";
import { TimelineRuler } from "@/components/timeline-ruler";
import type { ModelRunOut } from "@/lib/control-plane";
import type { SpanOut } from "@/lib/api";
import { computeTimeBounds } from "@/lib/span-timing";
import { flattenSpanTree, type SpanNode } from "@/lib/span-tree";

export function SpanTimeline({
  nodes,
  spans,
  culpritSpanId,
  modelRuns,
}: {
  nodes: SpanNode[];
  spans: SpanOut[];
  modelRuns: ModelRunOut[];
  /** The span the classifier (chunk 3.6) blamed for the failure, if any — highlighted in the row. */
  culpritSpanId?: string | null;
}) {
  if (nodes.length === 0) {
    return (
      <EmptyState
        title="No spans recorded"
        description="This run has no spans yet — the SDK may still be batching, or the run hasn't made any instrumented calls."
      />
    );
  }

  const flat = flattenSpanTree(nodes);
  const bounds = computeTimeBounds(spans);
  const modelRunsBySpan = new Map<string, ModelRunOut[]>();
  for (const modelRun of modelRuns) {
    const runs = modelRunsBySpan.get(modelRun.span_id) ?? [];
    runs.push(modelRun);
    modelRunsBySpan.set(modelRun.span_id, runs);
  }

  return (
    <div className="overflow-hidden rounded-lg border border-border bg-card">
      <div className="span-timeline-grid">
        <TimelineRuler bounds={bounds} />
        {flat.map((node, index) => (
          <SpanRow
            key={node.span.id}
            node={node}
            bounds={bounds}
            index={index}
            isCulprit={culpritSpanId != null && node.span.id === culpritSpanId}
            modelRuns={modelRunsBySpan.get(node.span.id) ?? []}
          />
        ))}
      </div>
    </div>
  );
}
