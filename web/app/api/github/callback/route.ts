import { NextResponse } from "next/server";

import { IngestApiError, postGitHubInstallCallback } from "@/lib/api";
import { projectScopeOrNull } from "@/lib/viewer";

export async function GET(request: Request) {
  const url = new URL(request.url);
  const redirectTarget = new URL("/projects", url.origin);

  const scope = await projectScopeOrNull();
  if (!scope) {
    redirectTarget.searchParams.set("github_error", "Sign in and select a project first.");
    return NextResponse.redirect(redirectTarget);
  }

  const installationIdRaw = url.searchParams.get("installation_id");
  const setupAction = url.searchParams.get("setup_action") ?? "";
  const state = url.searchParams.get("state");
  const code = url.searchParams.get("code") ?? undefined;

  const installationId = installationIdRaw ? Number(installationIdRaw) : NaN;
  if (
    !Number.isInteger(installationId) ||
    installationId <= 0 ||
    !state ||
    (setupAction !== "install" && setupAction !== "update" && setupAction !== "request")
  ) {
    redirectTarget.searchParams.set("github_error", "Missing or invalid GitHub installation parameters.");
    return NextResponse.redirect(redirectTarget);
  }

  try {
    const inst = await postGitHubInstallCallback(scope, {
      installation_id: installationId,
      setup_action: setupAction,
      state,
      code,
    });
    redirectTarget.searchParams.set(
      "github",
      inst.status === "pending_approval" ? "pending" : "connected"
    );
    return NextResponse.redirect(redirectTarget);
  } catch (err) {
    const message =
      err instanceof IngestApiError
        ? err.message
        : err instanceof Error
          ? err.message
          : "GitHub installation failed";
    redirectTarget.searchParams.set("github_error", message);
    return NextResponse.redirect(redirectTarget);
  }
}
