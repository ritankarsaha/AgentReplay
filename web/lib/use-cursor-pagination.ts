"use client";

import { useCallback, useState } from "react";

import type { PaginatedOut } from "@/lib/api";
import { mergeUniqueById } from "@/lib/pagination";

export function useCursorPagination<T extends { id: string }>({
  initialItems,
  initialNextCursor,
  buildUrl,
}: {
  initialItems: T[];
  initialNextCursor: string | null;
  buildUrl: (cursor: string) => string;
}) {
  const [items, setItems] = useState<T[]>(initialItems);
  const [nextCursor, setNextCursor] = useState<string | null>(initialNextCursor);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadMore = useCallback(async () => {
    if (!nextCursor || loading) return;
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(buildUrl(nextCursor), { cache: "no-store" });
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        const detail =
          body && typeof body === "object" && "detail" in body
            ? String(body.detail)
            : `Request failed (${res.status})`;
        throw new Error(detail);
      }
      const page = (await res.json()) as PaginatedOut<T>;
      setItems((prev) => mergeUniqueById(prev, page.items));
      setNextCursor(page.next_cursor);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load more");
    } finally {
      setLoading(false);
    }
  }, [nextCursor, loading, buildUrl]);

  return { items, nextCursor, loading, error, loadMore };
}
