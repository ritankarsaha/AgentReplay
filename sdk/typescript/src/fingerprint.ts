import { createHash } from "node:crypto";

function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(sortKeys);
  }
  if (value !== null && typeof value === "object") {
    const record = value as Record<string, unknown>;
    const sorted: Record<string, unknown> = {};
    for (const key of Object.keys(record).sort()) {
      const v = record[key];
      if (v !== undefined) {
        sorted[key] = sortKeys(v);
      }
    }
    return sorted;
  }
  return value;
}

/**
 * Stable SHA-256 hash of a request payload, matching the Python SDK's
 * `compute_fingerprint` (sorted keys, UTF-8 JSON).
 */
export function computeFingerprint(payload: Record<string, unknown>): string {
  const normalized = JSON.stringify(sortKeys(payload));
  return createHash("sha256").update(normalized, "utf8").digest("hex");
}
