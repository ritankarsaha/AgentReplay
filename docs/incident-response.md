# Production hardening and incident-response runbook

Operational runbook for the hosted AgentReplay service (`ingest` API on Fly.io,
Celery classifier `worker`, Postgres database, Redis broker, and Next.js viewer
on Vercel).

## 1. Production infrastructure baseline

### Managed Postgres (always-on + PITR)
- Run Postgres on a **paid, always-on tier** (for example Supabase Pro or managed
  RDS) with **auto-pause disabled** and **point-in-time recovery (PITR)** enabled.
  Free-tier databases pause after inactivity and surface as HTTP 500s on every
  DB-touching route.
- Keep `AGENTREPLAY_INGEST_DATABASE_SSL_MODE=require` in production.
- When connecting through a transaction-mode pooler (pgbouncer / Supabase pooler),
  `ingest/app/db.py` and `ingest/migrations/env.py` set `statement_cache_size=0`
  automatically.

### Worker memory sizing
- `ingest/fly.toml` sets **`512mb`** for the `worker` process group and `256mb`
  for `app`.
- **Do not lower `worker` to `256mb`**: the Celery prefork parent plus a
  classifier task child (`agentreplay.classify_run`) exceeds 256 MB (~91 MB child
  RSS on top of the Celery parent) and triggers a kernel OOM kill.

### Health, readiness, and uptime monitoring
| Endpoint | Purpose | Expected response |
|---|---|---|
| `GET /healthz` | Process liveness (Fly internal HTTP check) | `200 {"status": "ok"}` |
| `GET /readyz` | Database readiness (`SELECT 1` with `AGENTREPLAY_INGEST_READYZ_TIMEOUT_SECONDS`, default `3.0s`) | `200 {"status": "ok", "database": "ok"}` or `503 {"status": "unavailable", "database": "error"}` |

- Point external uptime monitors (for example Better Stack, Checkly, or UptimeRobot)
  at **both** `/healthz` and `/readyz` on a 1-minute interval, routing alerts to
  the maintainer paging channel (Slack/Discord + PagerDuty/SMS/email) so a
  database outage pages a maintainer **within 5 minutes**.
- Keep Fly's `[[http_service.checks]]` on `/healthz` so transient database blips
  do not restart healthy API machines while `/readyz` alerts operators.
- Publish the external monitor status on a public status page (for example
  Better Stack Status Page or Upptime) covering `Ingest API`, `Database
  Readiness`, and `Web Viewer`.

### Structured logging and error tracking
- `ingest` emits single-line JSON logs to stdout with `request_id` (read from a
  validated `X-Request-Id` header or generated as a UUID4 and echoed in the
  `X-Request-Id` response header).
- Logs intentionally **exclude** `Authorization` headers, `X-Viewer-Email`,
  query strings, request bodies, span payloads, and raw SQL parameters.
- Set `AGENTREPLAY_INGEST_SENTRY_DSN` (with `agentreplay-ingest[observability]`)
  to forward unhandled exceptions with `send_default_pii=False`, header/body
  scrubbing, and the `request_id` tag.

---

## 2. Automated backups and restore rehearsal

1. Enable **automated daily backups** plus **PITR** in your managed Postgres
   provider.
2. Rehearse and time a restore against a staging database before launch and after
   schema changes:

```bash
# 1. Record start time (UTC)
date -u

# 2. Take or fetch a snapshot (or trigger a managed PITR clone)
pg_dump --format=custom --no-owner --no-acl "$SOURCE_DATABASE_URL" -f backup.dump

# 3. Restore into a fresh target database
pg_restore --clean --if-exists --no-owner --no-acl --dbname="$TARGET_DATABASE_URL" backup.dump

# 4. Verify schema revision and readiness
cd ingest
AGENTREPLAY_INGEST_DATABASE_URL="$TARGET_ASYNC_DATABASE_URL" alembic current
curl -fsS https://<staging-ingest>/readyz

# 5. Record completion time (UTC) and log the RTO in the release/ops log
date -u
```

3. Smoke-test `GET /v1/runs` with a known project API key and confirm row counts
   for `projects`, `runs`, and `spans` match expectations before signing off.

---

## 3. Incident-response playbooks

### Severity and response targets
- **SEV-1 (Service down / DB unreachable / `/readyz` 503)**: Acknowledge page
  within 5 minutes; post initial update on the public status page within 15 minutes.
- **SEV-2 (Degraded / classifier worker OOM or Redis outage)**: Acknowledge within
  30 minutes; span ingestion (`POST /v1/spans`) continues even if Redis enqueueing
  fails (`classification.enqueue_failed`).

### Playbook A: Database unreachable (`/readyz` returns 503)
1. Check `fly logs -a agentreplay-ingest` for `readyz.db_error` or `http.unhandled_exception`
   events (note `error_type` and `request_id`).
2. Check the managed Postgres dashboard for pause state, connection saturation,
   storage exhaustion, or provider incident.
3. If paused on a non-production tier, wake/upgrade to an always-on tier; if
   connection-saturated, check pooler limits and restart stalled machines
   (`fly machine restart <id> -a agentreplay-ingest`).
4. Confirm `GET /readyz` returns `200 {"status": "ok", "database": "ok"}` and
   `agentreplay doctor` passes end-to-end before resolving the status page incident.

### Playbook B: Classifier worker OOM or stalled queue
1. Check `fly status -a agentreplay-ingest` and `fly logs -a agentreplay-ingest -p worker`.
2. Verify the `worker` VM has at least `512mb` memory (`fly scale show -a agentreplay-ingest`).
3. Look for `classifier.started` without a matching `classifier.completed`, or
   `classifier.failed` events.
4. Check Redis health (`redis-cli ping` / Redis provider dashboard). Remember
   `ingest` swallows enqueue errors so `POST /v1/spans` stays `202 Accepted`;
   after Redis recovers, re-trigger or inspect pending failed runs.

### Playbook C: Elevated 5xx responses
1. Grab the `request_id` returned in the 500 JSON body (`{"detail": "Internal server error", "request_id": "..."}`)
   or the `X-Request-Id` response header.
2. Filter logs by `request_id`:
   ```bash
   fly logs -a agentreplay-ingest | grep "<request_id>"
   ```
3. Inspect `error_type` and `stack` (and the matching Sentry event tagged with
   `request_id`).
4. Roll back the latest Fly release (`fly releases -a agentreplay-ingest`,
   `fly deploy --image ...`) if the regression was introduced by a deploy.

### Post-incident checklist
- Update the public status page to Resolved with a brief summary.
- Record incident timeline, root cause, `request_id` samples, and follow-up
  issues in a short postmortem before closing.
