"use client";

import { useCallback } from "react";

import { LoadMoreControls } from "@/components/load-more-controls";
import { RunsTable } from "@/components/runs-table";
import type { RunOut } from "@/lib/api";
import { useCursorPagination } from "@/lib/use-cursor-pagination";

export function PaginatedRunsTable({
  projectId,
  initialItems,
  initialNextCursor,
  totalCount,
}: {
  projectId: string;
  initialItems: RunOut[];
  initialNextCursor: string | null;
  totalCount: number | null;
}) {
  const buildUrl = useCallback(
    (cursor: string) =>
      `/api/runs?projectId=${encodeURIComponent(projectId)}&limit=50&cursor=${encodeURIComponent(cursor)}`,
    [projectId]
  );

  const { items, nextCursor, loading, error, loadMore } = useCursorPagination({
    initialItems,
    initialNextCursor,
    buildUrl,
  });

  if (items.length === 0) {
    return <p className="text-xs text-muted-foreground">No run records yet.</p>;
  }

  return (
    <div className="flex flex-col gap-2">
      <RunsTable runs={items} />
      <LoadMoreControls
        loaded={items.length}
        totalCount={totalCount}
        singular="run"
        hasMore={nextCursor !== null}
        loading={loading}
        error={error}
        onLoadMore={loadMore}
      />
    </div>
  );
}
