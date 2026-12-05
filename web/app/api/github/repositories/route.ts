import { NextResponse } from "next/server";

import { IngestApiError, getGitHubRepositories } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET() {
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }
  try {
    return NextResponse.json({ repositories: await getGitHubRepositories(scope) });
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
