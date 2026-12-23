import { Suspense } from "react";

import { EmptyState } from "@/components/empty-state";
import { LoginsTableSkeleton } from "@/components/logins-table-skeleton";
import { PaginatedLoginsTable } from "@/components/paginated-logins-table";
import { notFound } from "next/navigation";

import { getLoginEventsPage } from "@/lib/api";
import { getViewerContext, isAdminEmail } from "@/lib/viewer";

async function LoginsTableSection() {
  const page = await getLoginEventsPage({ limit: 50, includeTotal: true });

  if (page.items.length === 0) {
    return (
      <EmptyState
        title="No sign-ins yet"
        description="Google sign-ins to this viewer will appear here."
      />
    );
  }

  return (
    <PaginatedLoginsTable
      initialItems={page.items}
      initialNextCursor={page.next_cursor}
      totalCount={page.total_count}
    />
  );
}

export default async function LoginsPage() {
  // Operator-only: this lists every user's email across all tenants.
  const { email } = await getViewerContext();
  if (!isAdminEmail(email)) notFound();

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-4 px-6 py-10">
      <div>
        <h1 className="text-lg font-semibold">Logins</h1>
        <p className="text-sm text-muted-foreground">
          Everyone who has signed in to this viewer (operators only).
        </p>
      </div>
      <Suspense fallback={<LoginsTableSkeleton />}>
        <LoginsTableSection />
      </Suspense>
    </main>
  );
}
