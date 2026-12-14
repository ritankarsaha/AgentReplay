import { randomUUID } from "node:crypto";
import { SpanCollector } from "./collector.ts";
import type { AgentReplayConfig } from "./span.ts";

let currentConfig: AgentReplayConfig | null = null;
let currentRunId: string = randomUUID();
const spanStack: string[] = [];
const globalCollector = new SpanCollector();

export function getConfig(): AgentReplayConfig | null {
  return currentConfig;
}

export function setConfig(config: AgentReplayConfig | null): void {
  currentConfig = config;
}

export function getRunId(): string {
  return currentRunId;
}

export function setRunId(runId: string): void {
  currentRunId = runId;
}

export function resetRunId(): string {
  currentRunId = randomUUID();
  return currentRunId;
}

export function pushParentSpanId(spanId: string): void {
  spanStack.push(spanId);
}

export function popParentSpanId(): string | undefined {
  return spanStack.pop();
}

export function peekParentSpanId(): string | null {
  return spanStack.length > 0 ? spanStack[spanStack.length - 1] : null;
}

export function getCollector(): SpanCollector {
  return globalCollector;
}
