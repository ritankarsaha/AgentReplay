"use client";

import { Button } from "@/components/ui/button";
import { formatCountLabel } from "@/lib/pagination";

export function LoadMoreControls({
  loaded,
  totalCount,
  singular,
  plural,
  hasMore,
  loading,
  error,
  onLoadMore,
}: {
  loaded: number;
  totalCount: number | null;
  singular: string;
  plural?: string;
  hasMore: boolean;
  loading: boolean;
  error: string | null;
  onLoadMore: () => void;
}) {
  const summary = formatCountLabel(loaded, totalCount, singular, plural);

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
      <span className="text-xs text-muted-foreground">{summary}</span>
      <div className="flex items-center gap-3">
        {error && <span className="text-xs text-status-failure">{error}</span>}
        {hasMore && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onLoadMore}
            disabled={loading}
          >
            {loading ? "Loading…" : "Load more"}
          </Button>
        )}
      </div>
    </div>
  );
}
