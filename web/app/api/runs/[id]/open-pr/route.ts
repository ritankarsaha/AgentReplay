import { NextResponse } from "next/server";

import { IngestApiError, getRunPullRequest, postOpenRunPR } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET(
  _request: Request,
  ctx: RouteContext<"/api/runs/[id]/open-pr">
) {
  const { id } = await ctx.params;
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }
  try {
    const pr = await getRunPullRequest(scope, id);
    if (!pr) {
      return NextResponse.json({ detail: "no pull request opened for this run yet" }, { status: 404 });
    }
    return NextResponse.json(pr);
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

export async function POST(
  request: Request,
  ctx: RouteContext<"/api/runs/[id]/open-pr">
) {
  const { id } = await ctx.params;
  const scope = await projectScopeOrNull();
  if (!scope) {
    return NextResponse.json({ detail: "not signed in or no project selected" }, { status: 401 });
  }

  let entrypoint: unknown;
  let repositoryFullName: unknown;
  let baseBranch: unknown;
  try {
    const body = await request.json();
    entrypoint = body?.entrypoint;
    repositoryFullName = body?.repository_full_name;
    baseBranch = body?.base_branch;
  } catch {
    return NextResponse.json({ detail: "invalid JSON body" }, { status: 400 });
  }

  if (typeof entrypoint !== "string" || entrypoint.trim() === "") {
    return NextResponse.json({ detail: "entrypoint is required" }, { status: 400 });
  }

  const originHeader = request.headers.get("origin");
  const viewerBaseUrl =
    process.env.NEXT_PUBLIC_APP_URL?.trim() ||
    originHeader ||
    new URL(request.url).origin;

  try {
    const result = await postOpenRunPR(scope, id, {
      entrypoint: entrypoint.trim(),
      ...(typeof repositoryFullName === "string" && repositoryFullName.trim()
        ? { repository_full_name: repositoryFullName.trim() }
        : {}),
      ...(typeof baseBranch === "string" && baseBranch.trim()
        ? { base_branch: baseBranch.trim() }
        : {}),
      viewer_base_url: viewerBaseUrl,
    });
    return NextResponse.json(result);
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
