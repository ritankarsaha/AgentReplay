import { NextResponse } from "next/server";

import { IngestApiError, postGitHubRevoke } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function POST(request: Request) {
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  let uninstallOnGithub = false;
  try {
    const body = await request.json().catch(() => null);
    uninstallOnGithub = Boolean(body?.uninstall_on_github);
  } catch {
    uninstallOnGithub = false;
  }

  try {
    return NextResponse.json(await postGitHubRevoke(scope, uninstallOnGithub));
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
