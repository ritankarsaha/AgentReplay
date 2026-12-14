import { randomUUID } from "node:crypto";
import { computeFingerprint } from "../fingerprint.ts";
import type { Span, SpanError } from "../span.ts";
import { getCollector, getConfig, getRunId, peekParentSpanId } from "../state.ts";

export const EXCLUDED_REQUEST_FIELDS = new Set([
  "extra_headers",
  "extra_query",
  "extra_body",
  "timeout",
  "signal",
]);

export function buildRequestPayload(params: Record<string, unknown>): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(params)) {
    if (!EXCLUDED_REQUEST_FIELDS.has(k) && v !== undefined) {
      payload[k] = v;
    }
  }
  return payload;
}

export function buildResponsePayload(response: unknown, streaming: boolean): Record<string, unknown> {
  if (streaming) {
    return { streaming: true };
  }
  if (response !== null && typeof response === "object") {
    return response as Record<string, unknown>;
  }
  return { value: String(response) };
}

export function buildErrorPayload(err: unknown): SpanError {
  if (err instanceof Error) {
    return { type: err.name || "Error", message: err.message };
  }
  return { type: "Error", message: String(err) };
}

export function recordLlmSpan(opts: {
  name: string;
  requestPayload: Record<string, unknown>;
  responsePayload: Record<string, unknown> | null;
  errorPayload: SpanError | null;
  startedAt: Date;
  durationMs: number;
}): void {
  try {
    const config = getConfig();
    const fingerprint = computeFingerprint(opts.requestPayload);

    let recordedInput = opts.requestPayload;
    let recordedOutput: Record<string, unknown> | null = opts.responsePayload;

    if (config?.redact) {
      recordedInput = config.redact(recordedInput);
      if (recordedOutput !== null) {
        recordedOutput = config.redact(recordedOutput);
      }
    }

    const span: Span = {
      id: randomUUID(),
      run_id: getRunId(),
      parent_id: peekParentSpanId(),
      type: "llm",
      name: opts.name,
      input: recordedInput,
      output: recordedOutput,
      error: opts.errorPayload,
      started_at: opts.startedAt.toISOString(),
      duration_ms: opts.durationMs,
      fingerprint,
    };

    getCollector().add(span);
  } catch {
    // Recording must never break the host application.
    console.error(`agentreplay: failed to record span (${opts.name})`);
  }
}

export function wrapCreate<TParams extends Record<string, unknown>, TResult>(
  name: string,
  originalFn: (params: TParams, ...rest: unknown[]) => Promise<TResult>,
): (this: unknown, params: TParams, ...rest: unknown[]) => Promise<TResult> {
  return async function wrappedCreate(
    this: unknown,
    params: TParams,
    ...rest: unknown[]
  ): Promise<TResult> {
    const startedAt = new Date();
    const startMs = performance.now();
    const requestPayload = buildRequestPayload(params ?? {});
    const streaming = Boolean(params?.stream);

    try {
      const response = await originalFn.call(this, params, ...rest);
      const durationMs = Math.max(0, performance.now() - startMs);
      recordLlmSpan({
        name,
        requestPayload,
        responsePayload: buildResponsePayload(response, streaming),
        errorPayload: null,
        startedAt,
        durationMs,
      });
      return response;
    } catch (err) {
      const durationMs = Math.max(0, performance.now() - startMs);
      recordLlmSpan({
        name,
        requestPayload,
        responsePayload: null,
        errorPayload: buildErrorPayload(err),
        startedAt,
        durationMs,
      });
      throw err;
    }
  };
}
