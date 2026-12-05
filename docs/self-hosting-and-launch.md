# Operator guide: deploying the public service

Everything below is a one-time checklist for whoever runs the hosted service.
Nothing here is applied automatically.

## 1. Secrets

Generate one shared token and set it on **both** sides:

```bash
openssl rand -base64 32
```

| Where | Variable |
|---|---|
| Fly (ingest `app` + `worker`) | `AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN` |
| Vercel (viewer) | `INGEST_SERVICE_TOKEN` (replaces the old `INGEST_API_KEY`) |
| Vercel (viewer) | `AUTH_ADMIN_EMAILS` -- who can open `/logins` |
| Vercel (viewer) | `NEXT_PUBLIC_AGENTREPLAY_ENDPOINT` -- optional, display only |

## 2. Database migration (irreversible with data intact)

`0006_hash_api_keys_and_project_owner` replaces plaintext `projects.api_key`
with a SHA-256 hash (backfilled, so existing keys keep working) and **drops the
plaintext column**. Back up first (Supabase dashboard -> Database -> Backups),
then from `ingest/`: `alembic upgrade head`. Review `migrations/sql/0006_*.sql`.

Existing projects have `owner_email = NULL`: they keep working through their API
key, but won't appear in anyone's dashboard until you assign an owner:

```sql
UPDATE projects SET owner_email = 'you@example.com' WHERE id = 'resume-bot';
```

## 3. Deploy order

1. Migrate the database.
2. Deploy ingest (`flyctl deploy --config ingest/fly.toml --dockerfile ingest/Dockerfile .`
   from the repo root).
3. Deploy the viewer with the new env vars. (The new viewer talks to endpoints
   the old ingest doesn't have, so ingest must go first.)
4. Publish the SDK (below).

## 4. Publish the SDK to PyPI

```bash
python -m pip install build twine
python -m build            # dist/agentreplay-0.1.0*.whl + .tar.gz
twine check dist/*
twine upload dist/*        # irreversible: a version can never be re-uploaded
```

The `agentreplay` name must be available on PyPI -- check before you build
anything around it. Until published, `pip install agentreplay` in the docs and
dashboard will fail.

## 5. Monitoring, worker sizing, and operational limits

- **Health vs. readiness**: `GET /healthz` checks process liveness only (used by
  Fly's internal HTTP check). Point external uptime monitors and alerting at
  `GET /readyz`, which executes `SELECT 1` against Postgres (with a `3s` timeout
  by default) and returns `503` if the database is paused or unreachable.
- **Structured logs and error tracking**: `ingest` emits single-line JSON logs
  with `request_id` (`X-Request-Id` header) without logging PII or span
  payloads. Set `AGENTREPLAY_INGEST_SENTRY_DSN` (with
  `agentreplay-ingest[observability]`) for Sentry error tracking.
- **Worker memory floor**: Keep the Celery `worker` VM at **`512mb` minimum**
  (already set in `ingest/fly.toml`). At `256mb`, the Celery prefork parent plus
  the `agentreplay.classify_run` child process OOMs.
- **Database tier & backups**: Free-tier Postgres instances that auto-pause
  after inactivity take every DB-touching route down with 500s; use an always-on
  paid tier with PITR and automated daily backups. See
  [docs/incident-response.md](incident-response.md) for backup restore
  rehearsal steps and incident-response playbooks.
- Rate limits are in-process: with N Fly machines the real limit is N x the
  configured one. Move the counters to Redis if you need exact limits.
- Open signup (any Google account) is on unless `AUTH_ALLOWED_EMAILS` is set.
  Set it for a private beta.
- LLM-backed features (classification, test generation) cost you money per
  call; the per-project hourly cap is the only brake.
