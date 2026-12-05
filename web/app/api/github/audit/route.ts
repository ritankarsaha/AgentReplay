import { NextResponse } from "next/server";

import { IngestApiError, getGitHubAuditLogs } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET() {
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }
  try {
    return NextResponse.json({ events: await getGitHubAuditLogs(scope, 20) });
  } catch (err) {
    if (err instanceof IngestApiError) {
      return NextResponse.json({ detail: err.message }, { status: err.status });
    }
    return NextResponse.json(
      { detail: err instanceof Error ? err.message : "unknown error" },
      { status: 500 }
    );
  }
}
