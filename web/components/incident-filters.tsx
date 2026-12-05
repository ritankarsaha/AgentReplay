"use client";

import { useOptimistic, useTransition } from "react";
import { useRouter } from "next/navigation";

import {
  INCIDENT_STATUSES,
  buildIncidentsHref,
  hasActiveIncidentFilter,
  type IncidentFilter,
  type IncidentStatusFilter,
} from "@/lib/incidents";
import { cn } from "@/lib/utils";

const STATUS_OPTIONS: { value: IncidentStatusFilter | undefined; label: string }[] = [
  { value: undefined, label: "All" },
  ...INCIDENT_STATUSES.map((s) => ({
    value: s,
    label: s === "open" ? "Open" : "Resolved",
  })),
];

export function IncidentFilters({
  status,
  agentId,
  agents,
}: {
  status?: IncidentStatusFilter;
  agentId?: string;
  agents: { id: string; name: string }[];
}) {
  const router = useRouter();
  const [isPending, startTransition] = useTransition();
  const [optimistic, setOptimistic] = useOptimistic<IncidentFilter>({ status, agentId });

  function applyFilter(next: IncidentFilter) {
    startTransition(() => {
      setOptimistic(next);
      router.push(buildIncidentsHref(next));
    });
  }

  const hasUnknownAgent =
    Boolean(optimistic.agentId) && !agents.some((a) => a.id === optimistic.agentId);
  const filtered = hasActiveIncidentFilter(optimistic);

  return (
    <div
      className={cn(
        "flex flex-wrap items-center gap-3 transition-opacity",
        isPending && "opacity-70"
      )}
    >
      <div
        role="group"
        aria-label="Filter by status"
        className="inline-flex h-8 items-center rounded-lg border border-border bg-card p-0.5"
      >
        {STATUS_OPTIONS.map((option) => {
          const active = optimistic.status === option.value;
          return (
            <button
              key={option.label}
              type="button"
              aria-pressed={active}
              onClick={() => applyFilter({ status: option.value, agentId: optimistic.agentId })}
              className={cn(
                "h-full rounded-md px-2.5 text-xs font-medium transition-colors",
                active
                  ? "bg-secondary text-foreground"
                  : "text-muted-foreground hover:text-foreground"
              )}
            >
              {option.label}
            </button>
          );
        })}
      </div>

      <select
        aria-label="Filter by agent"
        value={optimistic.agentId ?? ""}
        onChange={(e) =>
          applyFilter({
            status: optimistic.status,
            agentId: e.target.value || undefined,
          })
        }
        className="h-8 rounded-lg border border-border bg-card px-2.5 text-xs text-foreground outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
      >
        <option value="">All agents</option>
        {agents.map((agent) => (
          <option key={agent.id} value={agent.id}>
            {agent.name}
          </option>
        ))}
        {hasUnknownAgent && optimistic.agentId && (
          <option value={optimistic.agentId}>{optimistic.agentId}</option>
        )}
      </select>

      {filtered && (
        <button
          type="button"
          onClick={() => applyFilter({})}
          className="text-xs text-muted-foreground underline-offset-4 transition-colors hover:text-foreground hover:underline"
        >
          Clear filters
        </button>
      )}
    </div>
  );
}
