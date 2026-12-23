import { NextRequest, NextResponse } from "next/server";

import { IngestApiError, NotFoundError, getRunsPage } from "@/lib/api";
import { parseLimit } from "@/lib/pagination";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET(request: NextRequest) {
  const { searchParams } = request.nextUrl;
  const projectId = searchParams.get("projectId");
  const scope = await projectScopeOrNull(projectId);
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  const cursor = searchParams.get("cursor");
  const limit = parseLimit(searchParams.get("limit"), 50);

  try {
    return NextResponse.json(await getRunsPage(scope, { limit, cursor }));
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
