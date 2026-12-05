import { NextResponse } from "next/server";

import { IngestApiError, putGitHubConfig, type GitHubProjectConfig } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function PUT(request: Request) {
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  let body: GitHubProjectConfig;
  try {
    body = (await request.json()) as GitHubProjectConfig;
  } catch {
    return NextResponse.json({ detail: "invalid JSON body" }, { status: 400 });
  }

  try {
    return NextResponse.json(await putGitHubConfig(scope, body));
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
