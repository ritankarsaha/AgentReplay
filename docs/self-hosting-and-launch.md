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

## 5. Known operational limits

- Rate limits and daily LLM spend caps are stored in Redis (`AGENTREPLAY_INGEST_REDIS_URL`) and shared across all `app` and `worker` instances.
  - Supported Redis deployments: standalone (`redis://` / `rediss://`), primary-replica (point `AGENTREPLAY_INGEST_REDIS_URL` at the writable primary endpoint), and Redis Sentinel (`sentinel://` / `redis+sentinel://host:26379/service_name/db`).
  - Multi-shard Redis Cluster setups that partition keys across hash slots are not supported for atomic multi-key rate-limit Lua scripts; `CROSSSLOT` errors follow `AGENTREPLAY_INGEST_RATE_LIMIT_FAILURE_POLICY` (`fail_closed` returns HTTP `503`, `fail_open` logs and allows) rather than falling back to non-atomic sequential checks.
- Set `AGENTREPLAY_INGEST_TRUSTED_PROXIES` (comma-separated IPs/CIDRs) when running behind a reverse proxy so `X-Forwarded-For` is parsed right-to-left only from trusted hops.
- LLM daily protection distinguishes priced models from unpriced models:
  - **Dollar-based spend protection** (`AGENTREPLAY_INGEST_LLM_DAILY_SPEND_CAP_USD`): enforced atomically in micro-USD for models with verified/configured pricing (`muse-spark`, or operator-supplied `AGENTREPLAY_INGEST_MODEL_PRICES_JSON`).
  - **Call-count protection** (`AGENTREPLAY_INGEST_LLM_DAILY_UNPRICED_CALL_CAP`, default `20` calls/day under `AGENTREPLAY_INGEST_LLM_UNPRICED_MODEL_POLICY=cap_calls`, or strict rejection via `block`): applied to models with no configured price so they cannot bypass daily protection without inventing token prices.
  - Cached responses (e.g. `generate-test` when an `assertion_spec` already exists) bypass LLM spend reservation while still enforcing general API request-rate limits (`AGENTREPLAY_INGEST_API_RATE_LIMIT_PER_MIN` / `AGENTREPLAY_INGEST_API_IP_RATE_LIMIT_PER_MIN`).
- Open signup (any Google account) is on unless `AUTH_ALLOWED_EMAILS` is set.
  Set it for a private beta.
- Supabase free tier auto-pauses after inactivity and takes every route down;
  use a paid plan for a public service.
