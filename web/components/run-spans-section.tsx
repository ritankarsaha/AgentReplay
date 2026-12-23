"use client";

import { useCallback, useMemo } from "react";

import { LoadMoreControls } from "@/components/load-more-controls";
import { RunStats } from "@/components/run-stats";
import { SpanTimeline } from "@/components/span-timeline";
import type { SpanOut } from "@/lib/api";
import { buildSpanTree } from "@/lib/span-tree";
import { useCursorPagination } from "@/lib/use-cursor-pagination";

export function RunSpansSection({
  runId,
  initialItems,
  initialNextCursor,
  totalCount,
  culpritSpanId,
}: {
  runId: string;
  initialItems: SpanOut[];
  initialNextCursor: string | null;
  totalCount: number | null;
  culpritSpanId?: string | null;
}) {
  const buildUrl = useCallback(
    (cursor: string) =>
      `/api/runs/${encodeURIComponent(runId)}/spans?limit=200&cursor=${encodeURIComponent(cursor)}`,
    [runId]
  );

  const { items, nextCursor, loading, error, loadMore } = useCursorPagination({
    initialItems,
    initialNextCursor,
    buildUrl,
  });

  const tree = useMemo(() => buildSpanTree(items), [items]);

  return (
    <>
      <RunStats spans={items} totalCount={totalCount} />
      <SpanTimeline nodes={tree} spans={items} culpritSpanId={culpritSpanId} />
      {items.length > 0 && (
        <LoadMoreControls
          loaded={items.length}
          totalCount={totalCount}
          singular="span"
          hasMore={nextCursor !== null}
          loading={loading}
          error={error}
          onLoadMore={loadMore}
        />
      )}
    </>
  );
}
