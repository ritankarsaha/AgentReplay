"use client";

import { useCallback } from "react";

import { IncidentList } from "@/components/incident-list";
import { LoadMoreControls } from "@/components/load-more-controls";
import type { IncidentOut } from "@/lib/control-plane";
import { useCursorPagination } from "@/lib/use-cursor-pagination";

export function PaginatedIncidentList({
  initialItems,
  initialNextCursor,
  totalCount,
  agentId,
  limit = 50,
}: {
  initialItems: IncidentOut[];
  initialNextCursor: string | null;
  totalCount: number | null;
  agentId?: string;
  limit?: number;
}) {
  const buildUrl = useCallback(
    (cursor: string) => {
      const q = new URLSearchParams({ limit: String(limit), cursor });
      if (agentId) q.set("agentId", agentId);
      return `/api/incidents?${q}`;
    },
    [agentId, limit]
  );

  const { items, nextCursor, loading, error, loadMore } = useCursorPagination({
    initialItems,
    initialNextCursor,
    buildUrl,
  });

  if (items.length === 0) {
    return <IncidentList incidents={items} />;
  }

  return (
    <div className="flex flex-col gap-2">
      <IncidentList incidents={items} />
      <LoadMoreControls
        loaded={items.length}
        totalCount={totalCount}
        singular="incident"
        hasMore={nextCursor !== null}
        loading={loading}
        error={error}
        onLoadMore={loadMore}
      />
    </div>
  );
}
