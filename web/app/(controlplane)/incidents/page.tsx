import Link from "next/link";

import { EmptyState } from "@/components/empty-state";
import { IncidentFilters } from "@/components/incident-filters";
import { IncidentList } from "@/components/incident-list";
import { getAgents, getIncidents } from "@/lib/control-plane";
import {
  describeEmptyIncidents,
  hasActiveIncidentFilter,
  parseIncidentFilter,
  toIncidentQuery,
} from "@/lib/incidents";
import { requireProjectScope } from "@/lib/viewer";

export default async function IncidentsPage({
  searchParams,
}: {
  searchParams: Promise<{ status?: string | string[]; agent?: string | string[]; agent_id?: string | string[] }>;
}) {
  const scope = await requireProjectScope();
  const filter = parseIncidentFilter(await searchParams);
  const [incidents, agents] = await Promise.all([
    getIncidents(scope, toIncidentQuery(filter, 100)),
    getAgents(scope),
  ]);

  const agentNames = Object.fromEntries(agents.map((a) => [a.id, a.name]));
  const filtered = hasActiveIncidentFilter(filter);
  const empty = describeEmptyIncidents(
    filter,
    filter.agentId ? agentNames[filter.agentId] : undefined
  );

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 px-6 py-10">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold">Incidents</h1>
          <p className="text-sm text-muted-foreground">Runs the scope guard or spend gate halted.</p>
        </div>
        <IncidentFilters
          status={filter.status}
          agentId={filter.agentId}
          agents={agents.map(({ id, name }) => ({ id, name }))}
        />
      </div>
      {incidents.length === 0 ? (
        <EmptyState title={empty.title} description={empty.description}>
          {filtered && (
            <Link
              href="/incidents"
              className="mt-2 inline-flex h-7 items-center rounded-md border border-border bg-background px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-muted"
            >
              Clear filters
            </Link>
          )}
        </EmptyState>
      ) : (
        <IncidentList incidents={incidents} agentNames={agentNames} />
      )}
    </main>
  );
}
