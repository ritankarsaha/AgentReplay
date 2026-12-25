"use client";

import { ArrowLeftRight, Link2 } from "lucide-react";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { CopyButton } from "@/components/copy-button";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import type { RunOut } from "@/lib/api";
import { buildCompareHref } from "@/lib/run-compare";
import { useOrigin } from "@/lib/use-browser";

function formatRunOption(run: RunOut): string {
  const parts = [run.id.slice(0, 8), run.status];
  if (run.agent_version) parts.push(run.agent_version);
  if (run.framework) parts.push(run.framework);
  if (run.failure_class) parts.push(run.failure_class);
  return parts.join(" · ");
}

function RunSelector({
  id,
  label,
  runs,
  value,
  onSelect,
}: {
  id: string;
  label: string;
  runs: RunOut[];
  value: string;
  onSelect: (runId: string) => void;
}) {
  const [customOpen, setCustomOpen] = useState(false);
  const [customId, setCustomId] = useState("");
  const knownOption = !value || runs.some((r) => r.id === value);

  return (
    <div className="flex min-w-0 flex-1 flex-col gap-1.5">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor={id} className="text-xs font-medium text-muted-foreground">
          {label}
        </label>
        <button
          type="button"
          onClick={() => setCustomOpen((prev) => !prev)}
          className="text-[0.7rem] text-muted-foreground underline-offset-4 hover:text-foreground hover:underline"
        >
          {customOpen ? "Hide ID input" : "Enter run ID"}
        </button>
      </div>
      <select
        id={id}
        value={value}
        onChange={(event) => onSelect(event.target.value)}
        className="h-9 w-full rounded-md border border-border bg-background px-2.5 font-mono text-xs text-foreground"
      >
        <option value="">Select a run…</option>
        {!knownOption && (
          <option value={value}>{value}</option>
        )}
        {runs.map((run) => (
          <option key={run.id} value={run.id}>
            {formatRunOption(run)}
          </option>
        ))}
      </select>
      {customOpen && (
        <form
          className="flex items-center gap-1.5"
          onSubmit={(event) => {
            event.preventDefault();
            const trimmed = customId.trim();
            if (!trimmed) return;
            onSelect(trimmed);
            setCustomId("");
            setCustomOpen(false);
          }}
        >
          <input
            type="text"
            value={customId}
            onChange={(event) => setCustomId(event.target.value)}
            placeholder="Paste full run ID…"
            aria-label={`${label} ID`}
            className="h-7 min-w-0 flex-1 rounded-md border border-border bg-background px-2 font-mono text-xs text-foreground placeholder:text-muted-foreground"
          />
          <Button type="submit" size="xs" variant="outline" disabled={!customId.trim()}>
            Load
          </Button>
        </form>
      )}
    </div>
  );
}

export function ComparePicker({
  runs,
  leftId,
  rightId,
  onlyDiffs = false,
}: {
  runs: RunOut[];
  leftId?: string;
  rightId?: string;
  onlyDiffs?: boolean;
}) {
  const router = useRouter();
  const origin = useOrigin();

  const navigate = (nextLeft?: string, nextRight?: string) => {
    router.push(
      buildCompareHref({
        left: nextLeft || undefined,
        right: nextRight || undefined,
        onlyDiffs,
      })
    );
  };

  const sharePath = buildCompareHref({ left: leftId, right: rightId, onlyDiffs });
  const shareUrl = leftId && rightId && origin ? `${origin}${sharePath}` : null;

  return (
    <Card>
      <CardContent className="flex flex-col gap-3">
        <div className="flex flex-col gap-3 md:flex-row md:items-end">
          <RunSelector
            id="compare-left-run"
            label="Baseline run (A)"
            runs={runs}
            value={leftId ?? ""}
            onSelect={(next) => navigate(next, rightId)}
          />
          <div className="flex items-center justify-center md:pb-0.5">
            <Button
              type="button"
              variant="outline"
              size="icon"
              aria-label="Swap runs"
              title="Swap baseline and comparison runs"
              disabled={!leftId && !rightId}
              onClick={() => navigate(rightId, leftId)}
            >
              <ArrowLeftRight className="size-3.5" />
            </Button>
          </div>
          <RunSelector
            id="compare-right-run"
            label="Comparison run (B)"
            runs={runs}
            value={rightId ?? ""}
            onSelect={(next) => navigate(leftId, next)}
          />
        </div>

        {leftId && rightId && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-2.5">
            <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <Link2 className="size-3.5" />
              Shareable comparison URL (accessible to project members)
            </span>
            <span className="flex max-w-full items-center gap-1.5 rounded-md border border-border bg-background px-2.5 py-1 font-mono text-xs text-muted-foreground">
              <span className="truncate">{shareUrl ?? sharePath}</span>
              <CopyButton value={shareUrl ?? sharePath} label="Copy comparison URL" />
            </span>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
