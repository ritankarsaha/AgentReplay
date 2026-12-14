export type SpanType = "llm" | "tool" | "node" | "checkpoint";

export interface SpanError {
  type: string;
  message: string;
  [key: string]: unknown;
}

export interface Span {
  id: string;
  run_id: string;
  parent_id: string | null;
  type: SpanType;
  name: string;
  input: Record<string, unknown>;
  output: unknown | null;
  error: SpanError | null;
  started_at: string;
  duration_ms: number;
  fingerprint: string;
}

export type RedactFn = (payload: Record<string, unknown>) => Record<string, unknown>;

export interface AgentReplayConfig {
  apiKey: string;
  endpoint?: string;
  projectId?: string | null;
  agentVersion?: string | null;
  framework?: string | null;
  flushIntervalMs?: number;
  maxBatchSize?: number;
  redact?: RedactFn | null;
}
