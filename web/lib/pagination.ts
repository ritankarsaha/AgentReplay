/** Pure pagination helpers shared between route handlers, client hooks, and unit tests. */

export function parseLimit(raw: string | null, fallback = 50, max = 200): number {
  const parsed = raw ? Number.parseInt(raw, 10) : fallback;
  if (!Number.isFinite(parsed) || parsed < 1) return fallback;
  return Math.min(parsed, max);
}

/** Append incoming items while preserving order and deduplicating by `id`. */
export function mergeUniqueById<T extends { id: string }>(existing: T[], incoming: T[]): T[] {
  if (incoming.length === 0) return existing;
  const seen = new Set(existing.map((item) => item.id));
  const merged = [...existing];
  for (const item of incoming) {
    if (!seen.has(item.id)) {
      seen.add(item.id);
      merged.push(item);
    }
  }
  return merged;
}

/** Format a concise count summary, clarifying loaded vs total when paginated. */
export function formatCountLabel(
  loaded: number,
  total: number | null,
  singular: string,
  plural = `${singular}s`
): string {
  const nounFor = (n: number) => (n === 1 ? singular : plural);
  if (total !== null && total > loaded) {
    return `Showing ${loaded.toLocaleString()} of ${total.toLocaleString()} ${nounFor(total)}`;
  }
  const count = total ?? loaded;
  return `${count.toLocaleString()} ${nounFor(count)}`;
}
