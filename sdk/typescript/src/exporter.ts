import type { AgentReplayConfig, Span } from "./span.ts";
import { SpanCollector } from "./collector.ts";

export const DEFAULT_FLUSH_INTERVAL_MS = 5_000;
export const DEFAULT_MAX_BATCH_SIZE = 100;
export const MAX_SPAN_BYTES = 1_000_000;
export const SPANS_PATH = "/v1/spans";
export const DEFAULT_ENDPOINT = "http://localhost:8000";

export type FetchFn = typeof fetch;

export interface ExporterOptions {
  collector?: SpanCollector;
  flushIntervalMs?: number;
  maxBatchSize?: number;
  fetchFn?: FetchFn;
}

/**
 * Drains the SpanCollector and POSTs batches to the ingest API on an interval.
 * Best-effort: failed batches are logged to stderr and dropped.
 */
export class AsyncBatchExporter {
  private readonly config: AgentReplayConfig;
  private readonly collector: SpanCollector;
  private readonly flushIntervalMs: number;
  private readonly maxBatchSize: number;
  private readonly fetchFn: FetchFn;
  private timer: ReturnType<typeof setInterval> | null = null;
  private flushing: Promise<void> | null = null;
  private warnedAuth = false;

  constructor(config: AgentReplayConfig, options?: ExporterOptions) {
    this.config = config;
    this.collector = options?.collector ?? new SpanCollector();
    this.flushIntervalMs = options?.flushIntervalMs ?? config.flushIntervalMs ?? DEFAULT_FLUSH_INTERVAL_MS;
    this.maxBatchSize = options?.maxBatchSize ?? config.maxBatchSize ?? DEFAULT_MAX_BATCH_SIZE;
    this.fetchFn = options?.fetchFn ?? fetch;
  }

  start(): void {
    if (this.timer !== null) {
      return;
    }
    this.timer = setInterval(() => {
      void this.flush();
    }, this.flushIntervalMs);
    if (typeof this.timer.unref === "function") {
      this.timer.unref();
    }
  }

  async flush(): Promise<void> {
    if (this.flushing) {
      await this.flushing;
      return;
    }
    this.flushing = this._drainAndSend();
    try {
      await this.flushing;
    } finally {
      this.flushing = null;
    }
  }

  async shutdown(): Promise<void> {
    if (this.timer !== null) {
      clearInterval(this.timer);
      this.timer = null;
    }
    await this.flush();
  }

  private async _drainAndSend(): Promise<void> {
    while (true) {
      const batch = this.collector.drain(this.maxBatchSize);
      if (batch.length === 0) {
        return;
      }
      await this._sendBatch(batch);
      if (batch.length < this.maxBatchSize) {
        return;
      }
    }
  }

  private async _sendBatch(spans: Span[]): Promise<void> {
    const payloadSpans: Span[] = [];
    for (const span of spans) {
      const serialized = JSON.stringify(span);
      const size = Buffer.byteLength(serialized, "utf8");
      if (size > MAX_SPAN_BYTES) {
        console.error(
          `agentreplay: dropping oversized span ${span.id} (${size} bytes > ${MAX_SPAN_BYTES})`,
        );
        continue;
      }
      payloadSpans.push(span);
    }

    if (payloadSpans.length === 0) {
      return;
    }

    const bodyDict: Record<string, unknown> = {
      agent_version: this.config.agentVersion ?? null,
      framework: this.config.framework ?? "typescript",
      spans: payloadSpans,
    };
    if (this.config.projectId) {
      bodyDict.project_id = this.config.projectId;
    }

    const endpoint = (this.config.endpoint ?? DEFAULT_ENDPOINT).replace(/\/+$/, "");
    const url = `${endpoint}${SPANS_PATH}`;

    try {
      const response = await this.fetchFn(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${this.config.apiKey}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(bodyDict),
      });

      if (response.status >= 400) {
        const text = await response.text().catch(() => "");
        console.error(
          `agentreplay: ingest returned ${response.status} for ${payloadSpans.length} span(s): ${text.slice(0, 200)}`,
        );
        if (response.status === 401 && !this.warnedAuth) {
          this.warnedAuth = true;
          console.error(
            "agentreplay: the API key was rejected -- check AGENTREPLAY_API_KEY.",
          );
        }
      }
    } catch (err) {
      console.error(
        `agentreplay: failed to export ${payloadSpans.length} span(s): ${err instanceof Error ? err.message : String(err)}`,
      );
    }
  }
}
