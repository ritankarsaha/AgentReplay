"use client";

import Link from "next/link";
import { useState } from "react";
import { ExternalLink, FlaskConical, GitPullRequest, Loader2, ScanSearch } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CodeFile } from "@/components/code-file";
import type {
  ClassificationStatus,
  GenerateTestResult,
  GeneratedTestPROut,
  OpenTestPRResult,
} from "@/lib/api";

type Status = "idle" | "loading" | "opening_pr" | "error" | "success";

export function GenerateTestCard({
  runId,
  classificationStatus = "done",
  githubReady = false,
  configuredRepo = null,
  existingPr = null,
}: {
  runId: string;
  classificationStatus?: ClassificationStatus;
  githubReady?: boolean;
  configuredRepo?: string | null;
  existingPr?: GeneratedTestPROut | null;
}) {
  const [entrypoint, setEntrypoint] = useState(existingPr?.entrypoint ?? "");
  const [status, setStatus] = useState<Status>("idle");
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [result, setResult] = useState<GenerateTestResult | null>(null);
  const [prState, setPrState] = useState<GeneratedTestPROut | null>(existingPr);
  const [prResult, setPrResult] = useState<OpenTestPRResult | null>(null);

  const isBusy = status === "loading" || status === "opening_pr";

  async function handleGenerate() {
    const trimmed = entrypoint.trim();
    if (!trimmed || isBusy) return;

    setStatus("loading");
    setErrorMessage(null);

    try {
      const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/generate-test`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entrypoint: trimmed }),
      });
      const body = await res.json().catch(() => null);

      if (!res.ok) {
        throw new Error((body && body.detail) || `request failed (${res.status})`);
      }

      setResult(body as GenerateTestResult);
      setStatus("success");
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "unknown error");
      setStatus("error");
    }
  }

  async function handleOpenPR() {
    const trimmed = entrypoint.trim();
    if (!trimmed || isBusy) return;

    setStatus("opening_pr");
    setErrorMessage(null);

    try {
      const res = await fetch(`/api/runs/${encodeURIComponent(runId)}/open-pr`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entrypoint: trimmed }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error((body && body.detail) || `request failed (${res.status})`);
      }

      const opened = body as OpenTestPRResult;
      setPrResult(opened);
      setPrState(opened);
      setResult({
        run_id: opened.run_id,
        fixture_filename: opened.fixture_filename,
        fixture_source: opened.fixture_source,
        test_filename: opened.test_filename,
        test_source: opened.test_source,
        assertion_spec: opened.assertion_spec,
      });
      setStatus("success");
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "unknown error");
      setStatus("error");
    }
  }

  const spec = result?.assertion_spec;
  const activePr = prResult ?? prState;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <FlaskConical className="size-4 text-muted-foreground" />
          Generate Test
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <p className="text-sm text-muted-foreground">
          Turns this recorded run into a runnable pytest file: every recorded tool call is mocked
          from the trace, the agent&apos;s entrypoint is replayed with the original input, and the
          result is checked against an assertion spec — generated automatically below if this run
          doesn&apos;t have one yet.
        </p>

        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="text"
              value={entrypoint}
              onChange={(event) => setEntrypoint(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") handleGenerate();
              }}
              placeholder="examples.langgraph_demo:main"
              disabled={isBusy}
              className="h-8 min-w-0 flex-1 rounded-lg border border-border bg-background px-2.5 font-mono text-sm text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50 sm:min-w-64"
            />
            <Button onClick={handleGenerate} disabled={isBusy || !entrypoint.trim()}>
              {status === "loading" ? (
                <Loader2 data-icon="inline-start" className="animate-spin" />
              ) : (
                <FlaskConical data-icon="inline-start" />
              )}
              Generate Test
            </Button>
            <Button
              variant="outline"
              onClick={handleOpenPR}
              disabled={isBusy || !entrypoint.trim() || !githubReady || classificationStatus !== "done"}
            >
              {status === "opening_pr" ? (
                <Loader2 data-icon="inline-start" className="animate-spin" />
              ) : (
                <GitPullRequest data-icon="inline-start" />
              )}
              {activePr && activePr.pr_state === "open" && activePr.pr_number
                ? `Update PR #${activePr.pr_number}`
                : "Open PR"}
            </Button>
          </div>
          <span className="text-xs text-muted-foreground">
            The Python import path to the function that ran this agent, as{" "}
            <code className="font-mono">module.path:function_name</code> — e.g.{" "}
            <code className="font-mono">examples.langgraph_demo:main</code>. Must be importable
            from wherever <code className="font-mono">pytest</code> will run.
          </span>
          {!githubReady ? (
            <span className="text-xs text-muted-foreground">
              Connect a GitHub App repository in{" "}
              <Link href="/projects" className="underline underline-offset-4 hover:text-foreground">
                API keys &amp; GitHub settings
              </Link>{" "}
              to open pull requests directly.
            </span>
          ) : (
            <span className="text-xs text-muted-foreground">
              Target repository: <code className="font-mono">{configuredRepo}</code>
              {classificationStatus !== "done" && " · awaiting failure classification before opening a PR"}
            </span>
          )}
        </div>

        {activePr && activePr.pr_url && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-status-ok/40 bg-status-ok/10 px-3 py-2 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="outline" className="border-status-ok/40 font-mono text-status-ok">
                {prResult ? prResult.action : activePr.pr_state}
              </Badge>
              <a
                href={activePr.pr_url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 font-mono font-medium text-foreground underline underline-offset-4"
              >
                {activePr.repository_full_name}#{activePr.pr_number}
                <ExternalLink className="size-3" />
              </a>
              <span className="font-mono text-muted-foreground">
                {activePr.branch_name} → {activePr.base_branch}
              </span>
            </div>
            <span className="font-mono text-muted-foreground">
              {activePr.test_path}
            </span>
          </div>
        )}

        {status === "error" && errorMessage && (
          <div className="rounded-sm border border-status-failure/40 bg-status-failure/10 px-2.5 py-1.5 font-mono text-xs text-status-failure">
            {errorMessage}
          </div>
        )}

        {status === "success" && result && (
          <div className="flex flex-col gap-2">
            {spec && (
              <div className="flex flex-col gap-1.5 rounded-md border border-border bg-muted/30 px-3 py-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  {spec.must_call_tools.map((tool) => (
                    <Badge key={`must-call-${tool}`} variant="outline" className="font-mono">
                      must call: {tool}
                    </Badge>
                  ))}
                  {spec.must_not_call_tools.map((tool) => (
                    <Badge key={`must-not-call-${tool}`} variant="outline" className="font-mono">
                      must not call: {tool}
                    </Badge>
                  ))}
                  {spec.max_steps !== null && (
                    <Badge variant="outline" className="font-mono">
                      max {spec.max_steps} step{spec.max_steps === 1 ? "" : "s"}
                    </Badge>
                  )}
                </div>
                {spec.rationale && <span className="text-sm text-foreground">{spec.rationale}</span>}
              </div>
            )}

            {spec?.semantic_rubric && (
              <div className="flex flex-col gap-1 rounded-md border border-border bg-muted/30 px-3 py-2">
                <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <ScanSearch className="size-3.5" />
                  Content check — judged by an LLM each time the test runs, not pre-computed
                </div>
                <span className="text-sm text-foreground">{spec.semantic_rubric}</span>
              </div>
            )}

            <CodeFile filename={result.fixture_filename} source={result.fixture_source} />
            <CodeFile filename={result.test_filename} source={result.test_source} defaultOpen />
            {prResult && (
              <CodeFile filename={prResult.spec_filename} source={prResult.spec_source} />
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
