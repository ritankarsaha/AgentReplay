import { NextRequest, NextResponse } from "next/server";

import { IngestApiError, NotFoundError } from "@/lib/api";
import { getIncidentsPage } from "@/lib/control-plane";
import { parseLimit } from "@/lib/pagination";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET(request: NextRequest) {
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  const { searchParams } = request.nextUrl;
  const cursor = searchParams.get("cursor");
  const agentId = searchParams.get("agentId") ?? undefined;
  const runId = searchParams.get("runId") ?? undefined;
  const status = searchParams.get("status") ?? undefined;
  const limit = parseLimit(searchParams.get("limit"), 50);

  try {
    return NextResponse.json(
      await getIncidentsPage(scope, { agentId, runId, status, limit, cursor })
    );
  } catch (err) {
    if (err instanceof NotFoundError) {
      return NextResponse.json({ detail: "not found" }, { status: 404 });
    }
    if (err instanceof IngestApiError) {
      return NextResponse.json({ detail: err.message }, { status: err.status });
    }
    return NextResponse.json(
      { detail: err instanceof Error ? err.message : "unknown error" },
      { status: 500 }
    );
  }
}
