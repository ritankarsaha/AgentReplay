"use client";

import {
  ChevronDown,
  ChevronRight,
  Clock,
  Filter,
  GitCompare,
  Layers,
  Minus,
  Plus,
  Search,
  Shuffle,
} from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";

import { CopyButton } from "@/components/copy-button";
import { EmptyState } from "@/components/empty-state";
import { ErrorBanner } from "@/components/error-banner";
import { JsonViewer } from "@/components/json-viewer";
import { RelativeTime } from "@/components/relative-time";
import { SpanTypeBadge } from "@/components/span-type-badge";
import { StatusBadge } from "@/components/status-badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Tag, type TagTone } from "@/components/ui/tag";
import type { RunDetailOut, SpanOut } from "@/lib/api";
import { formatDuration } from "@/lib/format";
import {
  buildCompareHref,
  type CompareSpanRow,
  type DiffKind,
  type RunComparison,
  type ValueDiffResult,
} from "@/lib/run-compare";
import { SPAN_TYPE_COLORS } from "@/lib/span-colors";
import { computeRunStats } from "@/lib/span-stats";
import { computeTimeBounds, timelinePosition, type TimeBounds } from "@/lib/span-timing";

const MAX_INDENT_DEPTH = 6;
const INDENT_PX = 14;

const DIFF_META: Record<DiffKind, { label: string; tone: TagTone; rowClass: string }> = {
  unchanged: {
    label: "match",
    tone: "muted",
    rowClass: "",
  },
  changed: {
    label: "changed",
    tone: "warn",
    rowClass: "border-l-2 border-l-status-divergence bg-status-divergence/[0.06]",
  },
  added: {
    label: "added",
    tone: "ok",
    rowClass: "border-l-2 border-l-status-ok bg-status-ok/[0.06]",
  },
  removed: {
    label: "removed",
    tone: "bad",
    rowClass: "border-l-2 border-l-status-failure bg-status-failure/[0.06]",
  },
};

function formatDeltaMs(deltaMs: number): string {
  const sign = deltaMs > 0 ? "+" : "-";
  return `${sign}${formatDuration(Math.abs(deltaMs))}`;
}

function formatDiffValue(value: unknown): string {
  if (value === undefined) return "undefined";
  const text = JSON.stringify(value);
  if (text === undefined) return String(value);
  return text.length > 140 ? `${text.slice(0, 137)}…` : text;
}

function hasPayload(data: unknown): boolean {
  if (data === null || data === undefined) return false;
  const text = JSON.stringify(data);
  return text !== "{}" && text !== "[]";
}

function RunSummaryCard({
  label,
  run,
  totalMs,
  spanCount,
  errorCount,
  deltaMs,
  deltaSpans,
}: {
  label: string;
  run: RunDetailOut;
  totalMs: number;
  spanCount: number;
  errorCount: number;
  deltaMs?: number;
  deltaSpans?: number;
}) {
  return (
    <Card size="sm">
      <CardContent className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Tag tone="muted" className="font-mono">
              {label}
            </Tag>
            <StatusBadge status={run.status} />
            <Link
              href={`/runs/${run.id}`}
              className="font-mono text-xs text-foreground underline-offset-4 hover:underline"
              title={run.id}
            >
              {run.id.slice(0, 12)}
            </Link>
            <CopyButton value={run.id} label="Copy run id" />
          </div>
          {run.failure_class && (
            <span className="font-mono text-xs text-status-failure">{run.failure_class}</span>
          )}
        </div>

        <div className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-4">
          <div className="flex flex-col">
            <span className="text-[0.6875rem] text-muted-foreground">Version</span>
            <span className="truncate font-mono text-xs text-foreground">
              {run.agent_version ?? "—"}
            </span>
          </div>
          <div className="flex flex-col">
            <span className="text-[0.6875rem] text-muted-foreground">Framework</span>
            <span className="truncate font-mono text-xs text-foreground">
              {run.framework ?? "—"}
            </span>
          </div>
          <div className="flex flex-col">
            <span className="text-[0.6875rem] text-muted-foreground">Duration</span>
            <span className="flex items-center gap-1 font-mono text-xs text-foreground">
              <Clock className="size-3 text-muted-foreground" />
              {formatDuration(totalMs)}
              {deltaMs !== undefined && deltaMs !== 0 && (
                <span className="text-[0.6875rem] text-muted-foreground">
                  ({formatDeltaMs(deltaMs)})
                </span>
              )}
            </span>
          </div>
          <div className="flex flex-col">
            <span className="text-[0.6875rem] text-muted-foreground">Spans / Err</span>
            <span className="flex items-center gap-1 font-mono text-xs text-foreground">
              <Layers className="size-3 text-muted-foreground" />
              {spanCount}
              {deltaSpans !== undefined && deltaSpans !== 0 && (
                <span className="text-[0.6875rem] text-muted-foreground">
                  ({deltaSpans > 0 ? `+${deltaSpans}` : deltaSpans})
                </span>
              )}
              <span className="text-muted-foreground">·</span>
              <span className={errorCount > 0 ? "text-status-failure" : "text-muted-foreground"}>
                {errorCount} err
              </span>
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>
            Started <RelativeTime iso={run.started_at} />
          </span>
          {run.diagnosis?.text && (
            <span className="max-w-full truncate text-foreground" title={run.diagnosis.text}>
              {run.diagnosis.text}
            </span>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

function SpanCell({
  span,
  depth,
  bounds,
  emptyMessage,
  deltaMs,
}: {
  span: SpanOut | null;
  depth: number;
  bounds: TimeBounds;
  emptyMessage: string;
  deltaMs?: number | null;
}) {
  if (!span) {
    return (
      <div className="flex min-h-[2.75rem] items-center px-3 py-2 font-mono text-xs text-muted-foreground/60 italic">
        {emptyMessage}
      </div>
    );
  }

  const color = SPAN_TYPE_COLORS[span.type] ?? "var(--border)";
  const { offsetPct, widthPct } = timelinePosition(span, bounds);

  return (
    <div
      className="flex min-w-0 flex-col justify-center gap-1 py-2 pr-3"
      style={{
        paddingLeft: `${Math.min(depth, MAX_INDENT_DEPTH) * INDENT_PX + 12}px`,
      }}
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <SpanTypeBadge type={span.type} />
        <span className="min-w-0 truncate font-mono text-xs text-foreground" title={span.name}>
          {span.name}
        </span>
        {span.error && (
          <Tag tone="bad" title={`${span.error.type}: ${span.error.message}`}>
            error
          </Tag>
        )}
        <span className="ml-auto flex shrink-0 items-center gap-1.5 font-mono text-[0.6875rem] text-muted-foreground">
          {formatDuration(span.duration_ms)}
          {deltaMs != null && Math.round(deltaMs) !== 0 && (
            <span className="text-muted-foreground/80">({formatDeltaMs(deltaMs)})</span>
          )}
        </span>
      </div>
      <div className="relative h-1.5 w-full overflow-hidden rounded-full bg-muted/60">
        <div
          className="absolute inset-y-0 rounded-full opacity-85"
          style={{
            left: `${offsetPct}%`,
            width: `${widthPct}%`,
            backgroundColor: color,
          }}
        />
      </div>
    </div>
  );
}

function FieldDiffBlock({ title, result }: { title: string; result: ValueDiffResult }) {
  if (result.diffs.length === 0) return null;

  return (
    <div className="flex flex-col gap-1 rounded-md border border-border bg-background/70 p-2.5">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-[0.6875rem] font-medium text-muted-foreground">
          {title} ({result.diffs.length}
          {result.truncated ? "+" : ""})
        </span>
        {result.truncated && (
          <span className="text-[0.6875rem] text-muted-foreground">showing first {result.diffs.length}</span>
        )}
      </div>
      <div className="flex flex-col gap-1 font-mono text-xs">
        {result.diffs.map((d, idx) => (
          <div key={`${d.path}-${idx}`} className="flex flex-col gap-0.5 rounded-sm bg-muted/30 px-2 py-1">
            <span className="text-[0.6875rem] text-muted-foreground">{d.path}</span>
            {(d.kind === "removed" || d.kind === "changed") && (
              <div className="flex items-start gap-1.5 break-all text-status-failure">
                <Minus className="mt-0.5 size-3 shrink-0" />
                <span>{formatDiffValue(d.left)}</span>
              </div>
            )}
            {(d.kind === "added" || d.kind === "changed") && (
              <div className="flex items-start gap-1.5 break-all text-status-ok">
                <Plus className="mt-0.5 size-3 shrink-0" />
                <span>{formatDiffValue(d.right)}</span>
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

function CompareRowDetails({ row }: { row: CompareSpanRow }) {
  const { left, right } = row;
  const showErrors = Boolean(left?.error || right?.error);
  const showInputs = hasPayload(left?.input) || hasPayload(right?.input);
  const showOutputs = hasPayload(left?.output) || hasPayload(right?.output);

  if (!showErrors && !showInputs && !showOutputs) {
    return (
      <div className="border-t border-border/70 bg-background/40 px-4 py-2 font-mono text-xs text-muted-foreground">
        No input, output, or error payloads recorded on this span.
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-2.5 border-t border-border/70 bg-background/50 px-4 py-3">
      {showErrors && (
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          <div>{left?.error && <ErrorBanner error={left.error} />}</div>
          <div>{right?.error && <ErrorBanner error={right.error} />}</div>
        </div>
      )}

      {row.outputChanged && <FieldDiffBlock title="Output differences" result={row.outputDiffs} />}
      {row.inputChanged && <FieldDiffBlock title="Input differences" result={row.inputDiffs} />}

      {(showInputs || showOutputs) && (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div className="flex flex-col gap-1.5">
            {left ? (
              <>
                <JsonViewer data={left.input} label="baseline input" />
                <JsonViewer data={left.output} label="baseline output" />
              </>
            ) : (
              <span className="font-mono text-xs text-muted-foreground/70">No baseline payloads</span>
            )}
          </div>
          <div className="flex flex-col gap-1.5">
            {right ? (
              <>
                <JsonViewer data={right.input} label="comparison input" />
                <JsonViewer data={right.output} label="comparison output" />
              </>
            ) : (
              <span className="font-mono text-xs text-muted-foreground/70">No comparison payloads</span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export function CompareView({
  leftRun,
  rightRun,
  comparison,
  initialOnlyDiffs = false,
}: {
  leftRun: RunDetailOut;
  rightRun: RunDetailOut;
  comparison: RunComparison;
  initialOnlyDiffs?: boolean;
}) {
  const [onlyDiffs, setOnlyDiffs] = useState(initialOnlyDiffs);
  const [typeFilter, setTypeFilter] = useState<string>("all");
  const [nameQuery, setNameQuery] = useState("");
  const [expandedKeys, setExpandedKeys] = useState<Set<string>>(() => {
    const initial = new Set<string>();
    for (const row of comparison.rows) {
      if (row.kind !== "unchanged" && initial.size < 25) {
        initial.add(row.key);
      }
    }
    return initial;
  });

  const leftBounds = useMemo(() => computeTimeBounds(leftRun.spans), [leftRun.spans]);
  const rightBounds = useMemo(() => computeTimeBounds(rightRun.spans), [rightRun.spans]);
  const leftStats = useMemo(() => computeRunStats(leftRun.spans), [leftRun.spans]);
  const rightStats = useMemo(() => computeRunStats(rightRun.spans), [rightRun.spans]);

  const spanTypes = useMemo(() => {
    const types = new Set<string>();
    for (const row of comparison.rows) {
      if (row.left) types.add(row.left.type);
      if (row.right) types.add(row.right.type);
    }
    return Array.from(types).sort();
  }, [comparison.rows]);

  const filteredRows = useMemo(() => {
    const q = nameQuery.trim().toLowerCase();
    return comparison.rows.filter((row) => {
      if (onlyDiffs && row.kind === "unchanged" && !row.reordered) return false;
      if (typeFilter !== "all") {
        const matchesType = row.left?.type === typeFilter || row.right?.type === typeFilter;
        if (!matchesType) return false;
      }
      if (q) {
        const matchesName =
          row.left?.name.toLowerCase().includes(q) || row.right?.name.toLowerCase().includes(q);
        if (!matchesName) return false;
      }
      return true;
    });
  }, [comparison.rows, onlyDiffs, typeFilter, nameQuery]);

  const toggleOnlyDiffs = () => {
    const next = !onlyDiffs;
    setOnlyDiffs(next);
    window.history.replaceState(
      null,
      "",
      buildCompareHref({ left: leftRun.id, right: rightRun.id, onlyDiffs: next })
    );
  };

  const toggleRow = (key: string) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const expandDiffRows = () => {
    setExpandedKeys(
      new Set(comparison.rows.filter((r) => r.kind !== "unchanged").map((r) => r.key))
    );
  };

  const collapseAll = () => {
    setExpandedKeys(new Set());
  };

  const { summary } = comparison;
  const sameRun = leftRun.id === rightRun.id;

  return (
    <div className="flex flex-col gap-4">
      {sameRun && (
        <div className="rounded-md border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
          You selected the same run on both sides — pick a different run for comparison run (B) to
          inspect differences.
        </div>
      )}

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <RunSummaryCard
          label="A · Baseline"
          run={leftRun}
          totalMs={leftBounds.totalMs}
          spanCount={leftStats.total}
          errorCount={leftStats.errorCount}
        />
        <RunSummaryCard
          label="B · Comparison"
          run={rightRun}
          totalMs={rightBounds.totalMs}
          spanCount={rightStats.total}
          errorCount={rightStats.errorCount}
          deltaMs={rightBounds.totalMs - leftBounds.totalMs}
          deltaSpans={rightStats.total - leftStats.total}
        />
      </div>

      <Card size="sm">
        <CardContent className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="flex items-center gap-1.5 text-xs font-medium text-foreground">
              <GitCompare className="size-3.5 text-muted-foreground" />
              {summary.total} aligned
            </span>
            <Tag tone={summary.changed > 0 ? "warn" : "muted"}>{summary.changed} changed</Tag>
            <Tag tone={summary.added > 0 ? "ok" : "muted"}>{summary.added} added</Tag>
            <Tag tone={summary.removed > 0 ? "bad" : "muted"}>{summary.removed} removed</Tag>
            <Tag tone="muted">{summary.unchanged} unchanged</Tag>
            {summary.reordered > 0 && (
              <Tag tone="info">
                <Shuffle className="size-3" />
                {summary.reordered} reordered
              </Tag>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="xs"
              variant={onlyDiffs ? "default" : "outline"}
              onClick={toggleOnlyDiffs}
              aria-pressed={onlyDiffs}
            >
              <Filter className="size-3" />
              Differences only
            </Button>

            <select
              aria-label="Filter by span type"
              value={typeFilter}
              onChange={(e) => setTypeFilter(e.target.value)}
              className="h-6 rounded-md border border-border bg-background px-2 font-mono text-xs text-foreground"
            >
              <option value="all">All types</option>
              {spanTypes.map((type) => (
                <option key={type} value={type}>
                  {type}
                </option>
              ))}
            </select>

            <div className="relative flex items-center">
              <Search className="pointer-events-none absolute left-2 size-3 text-muted-foreground" />
              <input
                type="search"
                value={nameQuery}
                onChange={(e) => setNameQuery(e.target.value)}
                placeholder="Filter span name…"
                aria-label="Filter by span name"
                className="h-6 w-36 rounded-md border border-border bg-background pl-6 pr-2 font-mono text-xs text-foreground placeholder:text-muted-foreground sm:w-44"
              />
            </div>

            <Button type="button" size="xs" variant="ghost" onClick={expandDiffRows}>
              Expand diffs
            </Button>
            <Button type="button" size="xs" variant="ghost" onClick={collapseAll}>
              Collapse all
            </Button>
          </div>
        </CardContent>
      </Card>

      {comparison.rows.length === 0 ? (
        <EmptyState
          title="No spans recorded"
          description="Neither run has any spans recorded yet."
        />
      ) : filteredRows.length === 0 ? (
        <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed border-border px-6 py-12 text-center">
          <p className="text-sm font-medium text-foreground">
            {onlyDiffs && typeFilter === "all" && !nameQuery.trim()
              ? "Runs match identically"
              : "No spans match the current filters"}
          </p>
          <p className="font-mono text-xs text-muted-foreground">
            {onlyDiffs && typeFilter === "all" && !nameQuery.trim()
              ? "All aligned spans have identical inputs, outputs, and errors."
              : "Try clearing the filter or showing unchanged spans."}
          </p>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => {
              if (onlyDiffs) toggleOnlyDiffs();
              setTypeFilter("all");
              setNameQuery("");
            }}
          >
            Show all spans
          </Button>
        </div>
      ) : (
        <div className="overflow-hidden rounded-lg border border-border bg-card">
          <div className="grid grid-cols-1 border-b border-border bg-muted/30 text-xs font-medium text-muted-foreground md:grid-cols-[1fr_auto_1fr]">
            <div className="px-3 py-2 font-mono">Baseline (A) · {leftRun.id.slice(0, 8)}</div>
            <div className="hidden border-x border-border px-3 py-2 text-center md:block">Diff</div>
            <div className="border-t border-border px-3 py-2 font-mono md:border-t-0">
              Comparison (B) · {rightRun.id.slice(0, 8)}
            </div>
          </div>

          <div className="divide-y divide-border">
            {filteredRows.map((row, index) => {
              const meta = DIFF_META[row.kind];
              const expanded = expandedKeys.has(row.key);
              const zebra = row.kind === "unchanged" && index % 2 === 1 ? "bg-white/[0.02]" : "";

              return (
                <div key={row.key} className={`${meta.rowClass} ${zebra}`}>
                  <div className="grid grid-cols-1 md:grid-cols-[1fr_minmax(130px,auto)_1fr]">
                    <SpanCell
                      span={row.left}
                      depth={row.depth}
                      bounds={leftBounds}
                      emptyMessage="— added in comparison —"
                    />

                    <div className="flex flex-wrap items-center justify-between gap-1.5 border-y border-border/60 bg-muted/20 px-2.5 py-1.5 md:flex-col md:justify-center md:border-x md:border-y-0">
                      <button
                        type="button"
                        onClick={() => toggleRow(row.key)}
                        aria-expanded={expanded}
                        className="inline-flex items-center gap-1 rounded-sm px-1 py-0.5 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
                        title={expanded ? "Hide span diff details" : "Inspect span payloads"}
                      >
                        {expanded ? (
                          <ChevronDown className="size-3.5" />
                        ) : (
                          <ChevronRight className="size-3.5" />
                        )}
                        <Tag tone={meta.tone}>{meta.label}</Tag>
                      </button>

                      <div className="flex flex-wrap items-center justify-center gap-1">
                        {row.outputChanged && <Tag tone="warn">output</Tag>}
                        {row.inputChanged && <Tag tone="warn">input</Tag>}
                        {row.errorChanged && <Tag tone="bad">error</Tag>}
                        {row.reordered && row.leftIndex !== null && row.rightIndex !== null && (
                          <Tag
                            tone="info"
                            title="Parallel call executed in a different sibling order"
                          >
                            #{row.leftIndex + 1}→#{row.rightIndex + 1}
                          </Tag>
                        )}
                      </div>
                    </div>

                    <SpanCell
                      span={row.right}
                      depth={row.depth}
                      bounds={rightBounds}
                      emptyMessage="— removed in comparison —"
                      deltaMs={row.durationDeltaMs}
                    />
                  </div>

                  {expanded && <CompareRowDetails row={row} />}
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
