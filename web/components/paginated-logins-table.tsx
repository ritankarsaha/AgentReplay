"use client";

import { useCallback } from "react";

import { LoadMoreControls } from "@/components/load-more-controls";
import { LoginsTable } from "@/components/logins-table";
import type { LoginEventOut } from "@/lib/api";
import { useCursorPagination } from "@/lib/use-cursor-pagination";

export function PaginatedLoginsTable({
  initialItems,
  initialNextCursor,
  totalCount,
}: {
  initialItems: LoginEventOut[];
  initialNextCursor: string | null;
  totalCount: number | null;
}) {
  const buildUrl = useCallback(
    (cursor: string) => `/api/logins?limit=50&cursor=${encodeURIComponent(cursor)}`,
    []
  );

  const { items, nextCursor, loading, error, loadMore } = useCursorPagination({
    initialItems,
    initialNextCursor,
    buildUrl,
  });

  return (
    <div className="flex flex-col gap-2">
      <LoginsTable events={items} />
      <LoadMoreControls
        loaded={items.length}
        totalCount={totalCount}
        singular="sign-in"
        hasMore={nextCursor !== null}
        loading={loading}
        error={error}
        onLoadMore={loadMore}
      />
    </div>
  );
}
