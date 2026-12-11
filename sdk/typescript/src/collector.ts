import type { Span } from "./span.ts";

/**
 * In-memory buffer for recorded spans before they are drained by the exporter.
 */
export class SpanCollector {
  private buffer: Span[] = [];

  add(span: Span): void {
    this.buffer.push(span);
  }

  drain(maxItems?: number): Span[] {
    if (maxItems === undefined || maxItems >= this.buffer.length) {
      const drained = this.buffer;
      this.buffer = [];
      return drained;
    }
    return this.buffer.splice(0, maxItems);
  }

  get size(): number {
    return this.buffer.length;
  }

  clear(): void {
    this.buffer = [];
  }
}
