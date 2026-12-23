import { NextRequest, NextResponse } from "next/server";

import { IngestApiError, NotFoundError, getRunSpansPage } from "@/lib/api";
import { parseLimit } from "@/lib/pagination";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET(request: NextRequest, ctx: RouteContext<"/api/runs/[id]/spans">) {
  const { id } = await ctx.params;
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  const { searchParams } = request.nextUrl;
  const cursor = searchParams.get("cursor");
  const limit = parseLimit(searchParams.get("limit"), 200);

  try {
    return NextResponse.json(await getRunSpansPage(scope, id, { limit, cursor }));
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
