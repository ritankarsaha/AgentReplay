import { AsyncBatchExporter, type ExporterOptions } from "./exporter.ts";
import type { AgentReplayConfig } from "./span.ts";
import { getCollector, getConfig, getRunId, resetRunId, setConfig, setRunId } from "./state.ts";

export * from "./span.ts";
export * from "./fingerprint.ts";
export * from "./redaction.ts";
export * from "./collector.ts";
export * from "./exporter.ts";
export * from "./patching/openai.ts";
export * from "./patching/anthropic.ts";
export { getCollector, getConfig, getRunId, resetRunId, setRunId } from "./state.ts";

let activeExporter: AsyncBatchExporter | null = null;

/**
 * Initialize the AgentReplay TypeScript recorder SDK and start the async batch exporter.
 */
export function init(config: AgentReplayConfig, exporterOptions?: ExporterOptions): AsyncBatchExporter {
  setConfig(config);
  if (activeExporter !== null) {
    return activeExporter;
  }
  activeExporter = new AsyncBatchExporter(config, {
    collector: getCollector(),
    ...exporterOptions,
  });
  activeExporter.start();
  return activeExporter;
}

export function getExporter(): AsyncBatchExporter | null {
  return activeExporter;
}

/**
 * Flush remaining spans and stop the active exporter.
 */
export async function shutdown(): Promise<void> {
  if (activeExporter !== null) {
    await activeExporter.shutdown();
    activeExporter = null;
  }
  setConfig(null);
}
