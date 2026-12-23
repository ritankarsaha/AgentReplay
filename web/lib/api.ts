/**
 * Typed server-side client for the AgentReplay ingest API
 * (mirrors `ingest/app/schemas.py`). Reads server-only env vars — never
 * import this from a `"use client"` component.
 */

export type RunStatus = "ok" | "failure" | "divergence" | "halted";
export type SpanType =
  | "llm"
  | "tool"
  | "node"
  | "checkpoint"
  | "policy"
  | "scope_violation"
  | "alert"
  | "message"
  | "data_read"
  | "decision"
  | "negotiation"
  | "screenshot";

// Chunk 3.6 (Sonnet/MAST classifier). "none" = not classified yet (either
// not a failure, or a failure not yet picked up by a Celery worker) —
// distinct from "done"/"error" so the UI can show a "classifying…" state.
export type ClassificationStatus = "none" | "done" | "error";

export interface SuggestedAssertion {
  type: "exact" | "structural" | "semantic";
  description: string;
}

export interface AssertionSpec {
  must_call_tools: string[];
  must_not_call_tools: string[];
  max_steps: number | null;
  no_exception: boolean;
  rationale: string;
  model: string;

  semantic_rubric: string | null;
}

export interface Diagnosis {
  failure_class?: string;
  culprit_span_id?: string | null;
  text?: string;
  suggested_assertion?: SuggestedAssertion;
  model?: string;
  backend?: string;
  classified_at?: string;
  error?: string;
  attempted_at?: string;
  assertion_spec?: AssertionSpec;
}


export interface GenerateTestResult {
  run_id: string;
  fixture_filename: string;
  fixture_source: string;
  test_filename: string;
  test_source: string;
  assertion_spec: AssertionSpec | null;
}

export interface RunOut {
  id: string;
  project_id: string;
  agent_version: string | null;
  framework: string | null;
  started_at: string;
  last_seen_at: string;
  status: RunStatus;
  failure_class: string | null;
  root_span_id: string | null;
  metadata: Record<string, unknown>;
  classification_status: ClassificationStatus;
  diagnosis: Diagnosis | null;
}

export interface SpanOut {
  id: string;
  run_id: string;
  parent_id: string | null;
  type: SpanType;
  name: string;
  input: Record<string, unknown>;
  // Any JSON value: a `@agentreplay.tool`-decorated function can return a
  // list/string/number/etc., not just an object (mirrors SpanOut.output in
  // ingest/app/schemas.py).
  output: unknown;
  error: { type: string; message: string } | null;
  started_at: string;
  duration_ms: number;
  fingerprint: string | null;
}

export interface RunDetailOut extends RunOut {
  spans: SpanOut[];
}

export interface PaginatedOut<T> {
  items: T[];
  next_cursor: string | null;
  total_count: number | null;
}

export interface PaginationParams {
  limit?: number;
  cursor?: string | null;
  includeTotal?: boolean;
}

export function buildPaginationQuery(
  params: PaginationParams & Record<string, string | number | boolean | null | undefined>
): URLSearchParams {
  const q = new URLSearchParams({ envelope: "true" });
  if (params.limit !== undefined) q.set("limit", String(params.limit));
  if (params.cursor) q.set("cursor", params.cursor);
  if (params.includeTotal) q.set("include_total", "true");
  for (const [k, v] of Object.entries(params)) {
    if (k === "limit" || k === "cursor" || k === "includeTotal") continue;
    if (v !== undefined && v !== null && v !== "") {
      q.set(k, String(v));
    }
  }
  return q;
}

export interface LoginEventOut {
  id: string;
  project_id: string;
  email: string;
  name: string | null;
  image: string | null;
  provider: string;
  created_at: string;
}

class IngestConfigError extends Error {}

function getConfig(): { baseUrl: string; serviceToken: string } {
  const baseUrl = process.env.INGEST_API_URL;
  const serviceToken = process.env.INGEST_SERVICE_TOKEN;

  if (!baseUrl || !serviceToken) {
    throw new IngestConfigError(
      "Missing INGEST_API_URL or INGEST_SERVICE_TOKEN. Copy web/.env.example to " +
        "web/.env.local and fill them in (the token must equal the ingest " +
        "service's AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN)."
    );
  }

  return { baseUrl, serviceToken };
}

/**
 * Who the viewer is acting for. The ingest API trusts these headers only
 * because they arrive with the server-side service token; `email` always
 * comes from the verified Auth.js session, never from the browser.
 */
export interface ViewerScope {
  email: string;
  projectId?: string;
}

function scopeHeaders(scope: ViewerScope): Record<string, string> {
  const { serviceToken } = getConfig();
  const headers: Record<string, string> = {
    Authorization: `Bearer ${serviceToken}`,
    Accept: "application/json",
    "X-Viewer-Email": scope.email,
  };
  if (scope.projectId) headers["X-Project-Id"] = scope.projectId;
  return headers;
}

export async function ingestFetch<T>(path: string, scope: ViewerScope): Promise<T> {
  const { baseUrl } = getConfig();

  const res = await fetch(`${baseUrl}${path}`, {
    headers: scopeHeaders(scope),
    cache: "no-store",
  });

  if (res.status === 404) {
    throw new NotFoundError(path);
  }

  if (!res.ok) {
    const body = await res.text();
    throw new Error(`ingest ${path} -> ${res.status}: ${body}`);
  }

  return (await res.json()) as T;
}

export class NotFoundError extends Error {}

export async function ingestFetchBinary(
  path: string,
  scope: ViewerScope | null
): Promise<{ body: ArrayBuffer; contentType: string } | null> {
  const { baseUrl, serviceToken } = getConfig();
  const headers = scope ? scopeHeaders(scope) : { Authorization: `Bearer ${serviceToken}` };
  const res = await fetch(`${baseUrl}${path}`, { headers, cache: "no-store" });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`ingest ${path} -> ${res.status}`);
  return { body: await res.arrayBuffer(), contentType: res.headers.get("content-type") ?? "application/octet-stream" };
}

export async function ingestFetchPublic<T>(path: string): Promise<T> {
  const { baseUrl, serviceToken } = getConfig();
  const res = await fetch(`${baseUrl}${path}`, {
    headers: { Authorization: `Bearer ${serviceToken}`, Accept: "application/json" },
    cache: "no-store",
  });
  if (res.status === 404) throw new NotFoundError(path);
  if (!res.ok) throw new Error(`ingest ${path} -> ${res.status}`);
  return (await res.json()) as T;
}

export class IngestApiError extends Error {
  constructor(
    public readonly status: number,
    detail: string
  ) {
    super(detail);
  }
}

export async function ingestWrite<T>(
  path: string,
  scope: ViewerScope | null,
  body?: unknown,
  method: "POST" | "PUT" | "DELETE" | "PATCH" = "POST"
): Promise<T> {
  const { baseUrl, serviceToken } = getConfig();
  const headers = scope
    ? scopeHeaders(scope)
    : { Authorization: `Bearer ${serviceToken}`, Accept: "application/json" };

  const res = await fetch(`${baseUrl}${path}`, {
    method,
    headers: { ...headers, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });

  if (!res.ok) {
    const parsed = await res.json().catch(() => null);
    const detail =
      (parsed && typeof parsed === "object" && "detail" in parsed && String(parsed.detail)) ||
      `ingest ${path} -> ${res.status}`;
    throw new IngestApiError(res.status, detail);
  }

  if (res.status === 204) {
    return undefined as T;
  }

  return (await res.json()) as T;
}

export interface ProjectOut {
  id: string;
  name: string;
  api_key_prefix: string | null;
  created_at: string;
}

/** Returned once, at creation/rotation -- the plaintext key is never retrievable again. */
export interface ProjectWithKey extends ProjectOut {
  api_key: string;
}

export async function listProjects(email: string): Promise<ProjectOut[]> {
  const data = await ingestFetch<{ projects: ProjectOut[] }>("/v1/account/projects", { email });
  return data.projects;
}

export function createProject(email: string, name: string): Promise<ProjectWithKey> {
  return ingestWrite<ProjectWithKey>("/v1/account/projects", { email }, { name });
}

export function rotateProjectKey(email: string, projectId: string): Promise<ProjectWithKey> {
  return ingestWrite<ProjectWithKey>(
    `/v1/account/projects/${encodeURIComponent(projectId)}/rotate-key`,
    { email }
  );
}

export async function getRunsPage(
  scope: ViewerScope,
  params: PaginationParams = {}
): Promise<PaginatedOut<RunOut>> {
  const q = buildPaginationQuery({ limit: params.limit ?? 50, cursor: params.cursor, includeTotal: params.includeTotal });
  return ingestFetch<PaginatedOut<RunOut>>(`/v1/runs?${q}`, scope);
}

export async function getRuns(scope: ViewerScope, limit = 50): Promise<RunOut[]> {
  const page = await getRunsPage(scope, { limit });
  return page.items;
}

export async function getRun(
  scope: ViewerScope,
  runId: string,
  opts: { includeSpans?: boolean } = {}
): Promise<RunDetailOut | null> {
  const query = opts.includeSpans === false ? "?include_spans=false" : "";
  try {
    return await ingestFetch<RunDetailOut>(`/v1/runs/${encodeURIComponent(runId)}${query}`, scope);
  } catch (err) {
    if (err instanceof NotFoundError) return null;
    throw err;
  }
}

export async function getRunSpansPage(
  scope: ViewerScope,
  runId: string,
  params: PaginationParams = {}
): Promise<PaginatedOut<SpanOut>> {
  const q = buildPaginationQuery({ limit: params.limit ?? 200, cursor: params.cursor, includeTotal: params.includeTotal });
  return ingestFetch<PaginatedOut<SpanOut>>(`/v1/runs/${encodeURIComponent(runId)}/spans?${q}`, scope);
}

export function postGenerateTest(
  scope: ViewerScope,
  runId: string,
  entrypoint: string
): Promise<GenerateTestResult> {
  return ingestWrite<GenerateTestResult>(
    `/v1/runs/${encodeURIComponent(runId)}/generate-test`,
    scope,
    { entrypoint }
  );
}

export interface RegressionCaseRef {
  id: string;
  title: string;
  entrypoint: string;
  priority: string;
  status: string;
}

export function postRegressionCase(
  scope: ViewerScope,
  runId: string,
  entrypoint: string,
  priority: string
): Promise<RegressionCaseRef> {
  return ingestWrite<RegressionCaseRef>("/v1/regression-cases", scope, {
    run_id: runId,
    entrypoint,
    priority,
  });
}

export function patchRegressionCaseStatus(
  scope: ViewerScope,
  caseId: string,
  status: string
): Promise<RegressionCaseRef> {
  return ingestWrite<RegressionCaseRef>(
    `/v1/regression-cases/${encodeURIComponent(caseId)}`,
    scope,
    { status },
    "PATCH"
  );
}

export interface HourBucketOut {
  hour_start: string;
  spans: number;
  llm_calls: number;
  tool_calls: number;
  error_spans: number;
  runs: number;
}

export interface HoursOut {
  buckets: HourBucketOut[];
  scanned_spans: number;
  truncated: boolean;
}

export interface HourRunOut {
  run_id: string;
  status: RunStatus;
  agent_version: string | null;
  framework: string | null;
  failure_class: string | null;
  spans: number;
  error_spans: number;
  first_at: string;
  last_at: string;
}

export interface BreakdownItemOut {
  type: string;
  name: string;
  count: number;
  errors: number;
  avg_ms: number;
  max_ms: number;
}

export interface HourErrorOut {
  span_id: string;
  run_id: string;
  type: string;
  name: string;
  at: string;
  error: { type?: string; message?: string };
}

export interface WindowOut {
  start: string;
  end: string;
  spans: number;
  llm_calls: number;
  tool_calls: number;
  error_spans: number;
  runs: HourRunOut[];
  breakdown: BreakdownItemOut[];
  errors: HourErrorOut[];
  per_minute: number[];
  scanned_spans: number;
  truncated: boolean;
}

/** Per-hour span counts for [startMs, endMs), bucketed on the viewer's local hours. */
export function getActivityHours(
  scope: ViewerScope,
  startMs: number,
  endMs: number,
  tzOffsetMinutes: number
): Promise<HoursOut> {
  const q = new URLSearchParams({
    start: new Date(startMs).toISOString(),
    end: new Date(endMs).toISOString(),
    tz_offset_minutes: String(tzOffsetMinutes),
  });
  return ingestFetch<HoursOut>(`/v1/activity/hours?${q}`, scope);
}

export function getActivityWindow(scope: ViewerScope, startMs: number, endMs: number): Promise<WindowOut> {
  const q = new URLSearchParams({
    start: new Date(startMs).toISOString(),
    end: new Date(endMs).toISOString(),
  });
  return ingestFetch<WindowOut>(`/v1/activity/window?${q}`, scope);
}

export async function getLoginEventsPage(
  params: PaginationParams = {}
): Promise<PaginatedOut<LoginEventOut>> {
  const { baseUrl, serviceToken } = getConfig();
  const q = buildPaginationQuery({ limit: params.limit ?? 50, cursor: params.cursor, includeTotal: params.includeTotal });
  const res = await fetch(`${baseUrl}/v1/auth-events?${q}`, {
    headers: { Authorization: `Bearer ${serviceToken}`, Accept: "application/json" },
    cache: "no-store",
  });
  if (!res.ok) {
    throw new Error(`ingest /v1/auth-events -> ${res.status}: ${await res.text()}`);
  }
  return (await res.json()) as PaginatedOut<LoginEventOut>;
}

export async function getLoginEvents(limit = 50): Promise<LoginEventOut[]> {
  const page = await getLoginEventsPage({ limit });
  return page.items;
}

/**
 * Called from `auth.ts`'s `events.signIn` -- best-effort by design (a
 * logging failure must never block a real sign-in), so this throws on
 * failure like every other write here and the caller is responsible for
 * catching it.
 */
export function postLoginEvent(event: {
  email: string;
  name?: string | null;
  image?: string | null;
  provider: string;
}): Promise<LoginEventOut> {
  return ingestWrite<LoginEventOut>("/v1/auth-events", null, event);
}

export interface QuotaMetricOut {
  used: number;
  limit: number | null;
  remaining: number | null;
  pct: number;
  warning: string | null;
  exceeded: boolean;
  overage: number;
  billed: number;
}

export interface UsageSummaryOut {
  project_id: string;
  period_month: string;
  deployment_mode: "hosted" | "self_hosted";
  metered: boolean;
  plan: string;
  plan_name: string;
  billing_status: string;
  spans: QuotaMetricOut;
  llm_spans: number;
  llm_calls: QuotaMetricOut;
  projects: QuotaMetricOut;
  seats: QuotaMetricOut;
  soft_warning: string | null;
  upgrade_url: string | null;
}

export interface PlanOut {
  id: string;
  name: string;
  monthly_spans: number | null;
  monthly_llm_calls: number | null;
  max_projects: number | null;
  max_seats: number | null;
  price_per_seat_usd: number;
  overage_price_per_1k_spans_usd: number | null;
  allow_overage: boolean;
  description: string;
}

export interface PlanCatalogOut {
  hosted: boolean;
  deployment_mode: "hosted" | "self_hosted";
  plans: PlanOut[];
}

export interface ProjectUsageRowOut {
  project_id: string;
  project_name: string;
  period_month: string;
  span_count: number;
  llm_span_count: number;
  server_llm_calls: number;
  billed_span_count: number;
  billable_span_target: number;
  billed_llm_calls: number;
  billable_llm_target: number;
}

export interface BillingAccountOut {
  hosted: boolean;
  deployment_mode: "hosted" | "self_hosted";
  stripe_configured: boolean;
  portal_available: boolean;
  owner_email: string;
  plan: string;
  plan_name: string;
  status: string;
  seat_count: number;
  project_count: number;
  max_projects: number | null;
  max_seats: number | null;
  monthly_spans_limit: number | null;
  monthly_llm_calls_limit: number | null;
  allow_overage: boolean;
  current_period_start: string | null;
  current_period_end: string | null;
  cancel_at_period_end: boolean;
  period_month: string;
  projects_usage: ProjectUsageRowOut[];
}

export interface CheckoutOut {
  session_id: string;
  url: string;
}

export interface PortalOut {
  url: string;
}

export interface SyncUsageOut {
  period_month: string;
  synced_spans: number;
  synced_llm_calls: number;
  projects_synced: number;
}

export function getUsageSummary(scope: ViewerScope, period?: string): Promise<UsageSummaryOut> {
  const qs = period ? `?period=${encodeURIComponent(period)}` : "";
  return ingestFetch<UsageSummaryOut>(`/v1/usage/summary${qs}`, scope);
}

export async function getBillingPlans(): Promise<PlanCatalogOut> {
  return ingestFetchPublic<PlanCatalogOut>("/v1/billing/plans");
}

export function getBillingAccount(email: string): Promise<BillingAccountOut> {
  return ingestFetch<BillingAccountOut>("/v1/billing/account", { email });
}

export function createBillingCheckout(
  email: string,
  plan: "pro" | "enterprise",
  urls?: { success_url?: string; cancel_url?: string }
): Promise<CheckoutOut> {
  return ingestWrite<CheckoutOut>("/v1/billing/checkout", { email }, { plan, ...urls });
}

export function createBillingPortal(email: string, return_url?: string): Promise<PortalOut> {
  return ingestWrite<PortalOut>("/v1/billing/portal", { email }, { return_url });
}

export function syncBillingUsage(email: string): Promise<SyncUsageOut> {
  return ingestWrite<SyncUsageOut>("/v1/billing/sync", { email });
}
