"use client";

import { useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  GitBranch,
  GitPullRequest,
  Loader2,
  RefreshCw,
  ShieldOff,
} from "lucide-react";

import { RelativeTime } from "@/components/relative-time";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import type {
  GitHubAuditLogOut,
  GitHubProjectConfig,
  GitHubStatusOut,
} from "@/lib/api";

export function GitHubIntegrationCard({
  projectName,
  initialStatus,
  initialAudit,
  banner,
  bannerError,
}: {
  projectName: string;
  initialStatus: GitHubStatusOut;
  initialAudit: GitHubAuditLogOut[];
  banner?: string | null;
  bannerError?: string | null;
}) {
  const [statusData, setStatusData] = useState<GitHubStatusOut>(initialStatus);
  const [config, setConfig] = useState<GitHubProjectConfig>(initialStatus.config);
  const [audit, setAudit] = useState<GitHubAuditLogOut[]>(initialAudit);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(bannerError ?? null);
  const [notice, setNotice] = useState<string | null>(
    banner === "connected"
      ? "GitHub App connected. Select a target repository below."
      : banner === "pending"
        ? "GitHub App installation requested and awaiting organization admin approval."
        : null
  );
  const [uninstallOnGithub, setUninstallOnGithub] = useState(false);

  const installation = statusData.installation;
  const isConnected = installation !== null && installation.status !== "revoked";
  const authorizedRepos = installation?.repositories ?? [];

  async function refreshAll() {
    const [statusRes, auditRes] = await Promise.all([
      fetch("/api/github/status"),
      fetch("/api/github/audit"),
    ]);
    if (statusRes.ok) {
      const next = (await statusRes.json()) as GitHubStatusOut;
      setStatusData(next);
      setConfig(next.config);
    }
    if (auditRes.ok) {
      const auditBody = (await auditRes.json()) as { events: GitHubAuditLogOut[] };
      setAudit(auditBody.events);
    }
  }

  async function handleConnect() {
    setBusy("connect");
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/github/install-url", { method: "POST" });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error((body && body.detail) || `request failed (${res.status})`);
      window.location.href = body.install_url;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start GitHub installation");
      setBusy(null);
    }
  }

  async function handleRefreshRepos() {
    setBusy("repos");
    setError(null);
    try {
      const res = await fetch("/api/github/repositories");
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error((body && body.detail) || `request failed (${res.status})`);
      await refreshAll();
      setNotice("Authorized repositories refreshed from GitHub.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to refresh repositories");
    } finally {
      setBusy(null);
    }
  }

  async function handleSaveConfig(event: React.FormEvent) {
    event.preventDefault();
    setBusy("save");
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/github/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(config),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error((body && body.detail) || `request failed (${res.status})`);
      setConfig(body as GitHubProjectConfig);
      await refreshAll();
      setNotice("Repository and path configuration saved.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save GitHub configuration");
    } finally {
      setBusy(null);
    }
  }

  async function handleRevoke() {
    if (!window.confirm("Revoke GitHub access for this project? Future PR operations will be blocked immediately.")) {
      return;
    }
    setBusy("revoke");
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/github/revoke", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uninstall_on_github: uninstallOnGithub }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error((body && body.detail) || `request failed (${res.status})`);
      await refreshAll();
      setNotice("GitHub access revoked for this project.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to revoke GitHub access");
    } finally {
      setBusy(null);
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2">
            <GitPullRequest className="size-4 text-muted-foreground" />
            GitHub App &amp; PR Integration ({projectName})
          </CardTitle>
          {installation ? (
            <Badge
              variant="outline"
              className={
                installation.status === "active"
                  ? "border-status-ok/40 bg-status-ok/10 text-status-ok"
                  : installation.status === "revoked"
                    ? "border-status-failure/40 bg-status-failure/10 text-status-failure"
                    : "border-border text-muted-foreground"
              }
            >
              {installation.status}
            </Badge>
          ) : (
            <Badge variant="outline" className="text-muted-foreground">
              not connected
            </Badge>
          )}
        </div>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <p className="text-sm text-muted-foreground">
          Connect a least-privilege GitHub App (<code className="font-mono">contents: write</code>,{" "}
          <code className="font-mono">pull_requests: write</code>) to open regression test pull
          requests directly from classified failures.
        </p>

        {!statusData.app_configured && (
          <div className="rounded-sm border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
            GitHub App server credentials are not configured yet (set{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_APP_ID</code>,{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_APP_SLUG</code>,{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_APP_PRIVATE_KEY</code>,{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_ID</code>,{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_APP_CLIENT_SECRET</code>, and{" "}
            <code className="font-mono">AGENTREPLAY_INGEST_GITHUB_STATE_SECRET</code>).
          </div>
        )}

        {notice && (
          <div className="flex items-center gap-2 rounded-sm border border-status-ok/40 bg-status-ok/10 px-3 py-2 text-xs text-status-ok">
            <CheckCircle2 className="size-3.5 shrink-0" />
            <span>{notice}</span>
          </div>
        )}

        {error && (
          <div className="flex items-center gap-2 rounded-sm border border-status-failure/40 bg-status-failure/10 px-3 py-2 font-mono text-xs text-status-failure">
            <AlertTriangle className="size-3.5 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            onClick={handleConnect}
            disabled={!statusData.app_configured || busy !== null}
          >
            {busy === "connect" ? (
              <Loader2 className="animate-spin" />
            ) : (
              <GitBranch />
            )}
            {isConnected ? "Reconfigure GitHub App" : "Connect GitHub App"}
          </Button>
          {isConnected && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={handleRefreshRepos}
              disabled={busy !== null}
            >
              {busy === "repos" ? <Loader2 className="animate-spin" /> : <RefreshCw />}
              Refresh repositories
            </Button>
          )}
          {installation && (
            <a
              href={installation.manage_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
            >
              GitHub settings
              <ExternalLink className="size-3" />
            </a>
          )}
        </div>

        {installation && (
          <div className="flex flex-col gap-2 rounded-md border border-border bg-muted/20 p-3 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono">
                installation #{installation.installation_id}
                {installation.account_login ? ` (${installation.account_login})` : ""}
              </span>
              <Badge variant="outline" className="font-mono">
                repos: {installation.repository_selection}
              </Badge>
              {Object.entries(installation.permissions).map(([perm, level]) => (
                <Badge key={perm} variant="outline" className="font-mono">
                  {perm}: {level}
                </Badge>
              ))}
            </div>
            {!installation.has_required_permissions && (
              <p className="font-mono text-status-failure">
                Missing required permissions: {installation.missing_permissions.join(", ")}
              </p>
            )}
          </div>
        )}

        {isConnected && (
          <form onSubmit={handleSaveConfig} className="flex flex-col gap-3 border-t border-border pt-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Target repository</span>
                <select
                  value={config.repository_full_name ?? ""}
                  onChange={(e) =>
                    setConfig((prev) => ({
                      ...prev,
                      repository_full_name: e.target.value || null,
                    }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2 font-mono text-xs"
                >
                  <option value="">Select an authorized repository…</option>
                  {authorizedRepos.map((repo) => (
                    <option key={repo} value={repo}>
                      {repo}
                    </option>
                  ))}
                </select>
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Base branch (blank = repo default)</span>
                <input
                  type="text"
                  value={config.base_branch ?? ""}
                  onChange={(e) =>
                    setConfig((prev) => ({
                      ...prev,
                      base_branch: e.target.value || null,
                    }))
                  }
                  placeholder="main"
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Test directory</span>
                <input
                  type="text"
                  value={config.test_dir}
                  onChange={(e) => setConfig((prev) => ({ ...prev, test_dir: e.target.value }))}
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Fixture directory</span>
                <input
                  type="text"
                  value={config.fixture_dir}
                  onChange={(e) => setConfig((prev) => ({ ...prev, fixture_dir: e.target.value }))}
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Spec directory</span>
                <input
                  type="text"
                  value={config.spec_dir}
                  onChange={(e) => setConfig((prev) => ({ ...prev, spec_dir: e.target.value }))}
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Branch name template</span>
                <input
                  type="text"
                  value={config.branch_name_template}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, branch_name_template: e.target.value }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Test filename template</span>
                <input
                  type="text"
                  value={config.test_filename_template}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, test_filename_template: e.target.value }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Fixture filename template</span>
                <input
                  type="text"
                  value={config.fixture_filename_template}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, fixture_filename_template: e.target.value }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">Spec filename template</span>
                <input
                  type="text"
                  value={config.spec_filename_template}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, spec_filename_template: e.target.value }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>

              <label className="flex flex-col gap-1 text-xs">
                <span className="text-muted-foreground">PR title template</span>
                <input
                  type="text"
                  value={config.pr_title_template}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, pr_title_template: e.target.value }))
                  }
                  className="h-8 rounded-md border border-border bg-background px-2.5 font-mono text-xs"
                />
              </label>
            </div>

            <div className="flex flex-wrap items-center gap-4 text-xs text-muted-foreground">
              <label className="inline-flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={config.commit_fixture}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, commit_fixture: e.target.checked }))
                  }
                />
                Commit fixture
              </label>
              <label className="inline-flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={config.commit_test}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, commit_test: e.target.checked }))
                  }
                />
                Commit test
              </label>
              <label className="inline-flex items-center gap-1.5">
                <input
                  type="checkbox"
                  checked={config.commit_spec}
                  onChange={(e) =>
                    setConfig((prev) => ({ ...prev, commit_spec: e.target.checked }))
                  }
                />
                Commit spec
              </label>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2">
              <Button type="submit" size="sm" disabled={busy !== null}>
                {busy === "save" && <Loader2 className="animate-spin" />}
                Save configuration
              </Button>
              <div className="flex flex-wrap items-center gap-3">
                <label className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
                  <input
                    type="checkbox"
                    checked={uninstallOnGithub}
                    onChange={(e) => setUninstallOnGithub(e.target.checked)}
                  />
                  Also uninstall on GitHub
                </label>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleRevoke}
                  disabled={busy !== null}
                >
                  {busy === "revoke" ? <Loader2 className="animate-spin" /> : <ShieldOff />}
                  Revoke access
                </Button>
              </div>
            </div>
          </form>
        )}

        {audit.length > 0 && (
          <details className="border-t border-border pt-3 text-xs">
            <summary className="cursor-pointer text-muted-foreground hover:text-foreground">
              Recent GitHub audit events ({audit.length})
            </summary>
            <ul className="mt-2 flex flex-col gap-1 font-mono">
              {audit.map((ev) => (
                <li key={ev.id} className="flex flex-wrap items-center justify-between gap-2 text-muted-foreground">
                  <span>
                    <span className="text-foreground">{ev.action}</span>
                    {ev.repository_full_name ? ` · ${ev.repository_full_name}` : ""}
                    {` · by ${ev.actor}`}
                  </span>
                  <RelativeTime iso={ev.created_at} />
                </li>
              ))}
            </ul>
          </details>
        )}
      </CardContent>
    </Card>
  );
}
