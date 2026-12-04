# Ingest observability — contract

Status: **Phases 0-1 done** (contract, config, structured logs, request ids).
Metrics, `/readyz`, dashboards and alerts land in later phases; this file is the
single source of truth they must match. If code and this file
disagree, fix one of them in the same PR.

Scope: the hosted ingest service (`ingest/`): the FastAPI `app` process and the
Celery `worker` process. It answers four operator questions without ever
logging customer payloads:

1. Is ingest slow or erroring? (request rate / latency / errors)
2. Are we dropping spans? (throughput and rejections, by reason)
3. Is the classifier queue backing up? (queue depth, task queue wait)
4. Are classifications failing? (task and classification outcomes)

## Non-negotiable rule: no customer payloads

Spans carry LLM prompts, responses and tool I/O. Telemetry may contain only
**ids, counts, durations, statuses and fixed enums**.

- **Metrics labels** are limited to: `method`, `route` (the route *template*,
  e.g. `/v1/runs/{run_id}`, never the raw path), `status_class` (`2xx`..`5xx`),
  `backend`, `outcome`, `reason`, `task`, `state`, `check`, `failure_class`
  (fixed MAST set). No project id, run id, user id, or any user-supplied
  string. Those belong in logs, not metrics (cardinality and privacy).
- **Logs** use an *allowlist* of fields (see "Logging" below). Unknown
  `extra=` keys are dropped, so a payload field cannot appear by construction.
  Request/response bodies, headers and query strings are never logged.
- **Stored errors** (`runs.diagnosis["error"]`) are reduced to
  `ExceptionClass: first 200 chars`, newlines stripped.

## Logging (implemented: `ingest/app/observability.py`, `ingest/app/errors.py`)

One JSON object per line on stderr (`LOG_FORMAT=text` renders the *same*
fields for humans). Output keys, in order: `ts, level, logger, msg, request_id,
method, route, status, duration_ms, project_id, run_id, task, error_type,
error_location`. `ts` is UTC ISO-8601 with milliseconds and a `Z` suffix; keys
with no value are omitted.

How "no payloads" is enforced (each rule has a test that plants a sentinel
string and fails if it reaches the output):

1. **Allowlist.** Only the keys above can be emitted; other `extra=` keys are dropped.
2. **Events are static.** Our loggers (`agentreplay.*`) render the literal
   message template, never `msg % args`. Write `logger.warning("enqueue_failed",
   extra={...})`, not `logger.warning(f"... {exc}")`. Third-party loggers are
   also template-only (so e.g. `celery`/`openai`/`httpx` can't leak arguments);
   only `uvicorn` lifecycle lines are interpolated.
3. **No tracebacks, no exception messages.** `error_type` is the class name;
   `error_location` is `file:line:function` frames, innermost first (no source,
   locals or message).
4. **Coercion.** Values are primitives only (anything else becomes its type
   name), control characters are replaced (no forged lines), `msg` ≤ 300 chars,
   other values ≤ 200.

**Request ids.** `X-Request-ID` is accepted if it matches `^[A-Za-z0-9_-]{8,64}$`,
otherwise a uuid4 hex is generated (a malformed value is replaced, never echoed).
It is returned on *every* response (incl. 401/404/413/429/500) and exposed to
browsers via CORS. `RequestContextMiddleware` is the outermost middleware.

**Access log.** One record per request, `msg="request"`: `method`, `route`
(the *template*, or `unmatched`), `status`, `duration_ms`, plus `request_id` and
`project_id` (bound once auth resolves). Level: `DEBUG` for `/healthz`,
`/readyz`, `/metrics` (so a 30s probe doesn't drown traffic), else `ERROR` for
5xx, `WARNING` for 4xx, `INFO` otherwise. uvicorn's own access log is disabled.

**Unhandled exceptions** become `500 {"detail":"Internal server error",
"request_id":"..."}` and one `unhandled_exception` record (class + frames). Give
the `request_id` to support to find the access line and the error line.

**Events emitted today:** `request`, `unhandled_exception`,
`classification_enqueue_failed`, `classification_failed`, `task_started`,
`task_finished`, `task_failed` (the task ones carry `task` and `run_id`).

**Stored errors.** `runs.diagnosis["error"]` is `safe_error(exc)`:
`ClassName: message`, whitespace-collapsed, ≤ 200 chars. This is the only place
a message is retained (it is shown to the owning project in the viewer); logs
never carry it.

**Known gap (follow-up):** the API request id is not propagated into the Celery
task, so an API line and its worker lines are joined by `run_id`, not
`request_id`.

## Configuration

All variables are prefixed `AGENTREPLAY_INGEST_` (see `ingest/.env.example`).

| Setting | Default | Meaning |
|---|---|---|
| `METRICS_TOKEN` | unset | Bearer token for `GET /metrics`. **Unset/empty = endpoint returns 404.** |
| `LOG_FORMAT` | `json` | `json` (production) or `text` (local). Never changes which fields are logged. |
| `LOG_LEVEL` | `INFO` | `CRITICAL`/`ERROR`/`WARNING`/`INFO`/`DEBUG` (case-insensitive). |
| `QUEUE_NAME` | `celery` | Celery queue for classifier tasks **and** the Redis list the depth gauge reads. |
| `READINESS_TIMEOUT_S` | `2.0` | Per-dependency budget for `/readyz` (`0 < x <= 4`; Fly's check allows 5s). |
| `QUEUE_DEPTH_CACHE_S` | `5.0` | Reuse a sampled queue depth this long so scrapes can't hammer Redis. |

## Endpoints

| Endpoint | Purpose | Checks dependencies? | Use for |
|---|---|---|---|
| `GET /healthz` | **Liveness**: the process is up and serving. | No (always `{"status":"ok"}`) | Process restart decisions; `agentreplay doctor`. |
| `GET /readyz` | **Readiness**: this instance can serve ingest. | DB `SELECT 1` (hard), Redis `PING` (soft) | **Traffic routing** (Fly http check). |
| `GET /metrics` | Prometheus exposition. | No | Prometheus scrape; bearer-token gated. |

Related: issue #82 (DB readiness probe + "document which probe is for traffic
routing") is delivered by `/readyz` in Phase 3.

`/readyz` semantics:

- **Database is a hard dependency.** Failure or timeout → `503`, status
  `unavailable`.
- **Redis (Celery broker) is a soft dependency.** Ingest must keep accepting
  spans when the broker is down (`routers/spans.py` already swallows enqueue
  errors). Failure → `200`, status `degraded`, `"broker":"degraded"`, and the
  `BrokerDegraded` alert pages instead.
- Each check is bounded by `READINESS_TIMEOUT_S`; error text is reduced to a
  class name (the DB URL contains credentials and must never be echoed).
- Body: `{"status":"ok|degraded|unavailable","checks":{"database":"ok|fail","broker":"ok|degraded"}}`.

## Metric dictionary

Namespace `ar_`. Histogram buckets for HTTP: 5ms … 10s.

### API process

| Metric | Type | Labels |
|---|---|---|
| `ar_http_requests_total` | counter | `method, route, status_class` |
| `ar_http_request_duration_seconds` | histogram | `method, route` |
| `ar_http_in_flight` | gauge | — |
| `ar_spans_ingested_total` | counter | — |
| `ar_ingest_batches_total` | counter | `outcome` |
| `ar_ingest_batch_size_spans` | histogram | — |
| `ar_ingest_rejected_total` | counter | `reason` ∈ `body_too_large, batch_too_large, rate_limited, project_mismatch, foreign_run, auth` |
| `ar_classification_enqueue_total` | counter | `outcome` ∈ `ok, skipped_unconfigured, error` |
| `ar_readiness` | gauge (1/0) | `check` ∈ `database, broker` |
| `ar_broker_up` | gauge (1/0) | — |
| `ar_celery_queue_depth` | gauge | — (tasks *waiting*; in-flight tasks have left the list) |

### Worker process (port 9101)

| Metric | Type | Labels |
|---|---|---|
| `ar_celery_tasks_total` | counter | `task, state` ∈ `received, started, succeeded, failed, retried` |
| `ar_celery_task_duration_seconds` | histogram | `task` |
| `ar_celery_task_queue_wait_seconds` | histogram | `task` |
| `ar_classifications_total` | counter | `backend, outcome` ∈ `done, error, skipped` |
| `ar_classification_duration_seconds` | histogram | `backend` |
| `ar_failure_class_total` | counter | `failure_class` (fixed MAST set) |

A classifier failure is *caught* and stored on the run (the Celery task still
"succeeds"), so `ar_classifications_total{outcome="error"}` is the business
signal; `ar_celery_tasks_total{state="failed"}` only covers crashes.

## Decisions (Phase 0)

- **OpenTelemetry: not used.** Prometheus alone satisfies the requirement and
  keeps the dependency footprint small. Revisit for distributed tracing.
- **Celery worker runs single-process** (`--pool=solo`) so in-process metrics
  are the whole truth; prefork would need `PROMETHEUS_MULTIPROC_DIR`. One task
  per failure is low volume for a 512MB VM.
- **Rate-limit counters are per machine**: `security.RateLimiter` is in-process.
- **Out of scope**: SDK-side drop counters (`agentreplay/exporter.py` drops
  oversized spans / failed batches; the server cannot see them).
