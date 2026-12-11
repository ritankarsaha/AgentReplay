import type { RedactFn } from "./span.ts";

export const DEFAULT_PII_FIELD_NAMES: ReadonlySet<string> = new Set([
  "email",
  "e-mail",
  "phone",
  "phone_number",
  "ssn",
  "social_security_number",
  "password",
  "passwd",
  "secret",
  "api_key",
  "apikey",
  "access_token",
  "refresh_token",
  "auth_token",
  "authorization",
  "credit_card",
  "card_number",
  "cvv",
  "address",
  "dob",
  "date_of_birth",
]);

export const REDACTED_VALUE = "[REDACTED]";

/**
 * Build a `redact` callback that masks values of known PII/secret fields.
 * Walks a span's input/output object recursively (including nested arrays),
 * replacing any key matching `fieldNames` (case-insensitive) with `replacement`.
 */
export function redactFields(
  fieldNames?: Iterable<string>,
  options?: { replacement?: string },
): RedactFn {
  const replacement = options?.replacement ?? REDACTED_VALUE;
  const names = new Set<string>(
    Array.from(fieldNames ?? DEFAULT_PII_FIELD_NAMES, (n) => n.toLowerCase()),
  );

  function walk(value: unknown): unknown {
    if (Array.isArray(value)) {
      return value.map(walk);
    }
    if (value !== null && typeof value === "object") {
      const record = value as Record<string, unknown>;
      const out: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(record)) {
        out[k] = names.has(k.toLowerCase()) ? replacement : walk(v);
      }
      return out;
    }
    return value;
  }

  return (payload: Record<string, unknown>) => walk(payload) as Record<string, unknown>;
}

export const redactPii: RedactFn = redactFields();
