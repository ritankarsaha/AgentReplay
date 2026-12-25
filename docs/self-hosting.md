# Self-hosting

AgentReplay has three parts. The SDK is a Python package; the other two make up the hosted service and can be run yourself.

| Part | Path | Needs |
|---|---|---|
| **SDK + CLI** | `agentreplay/` | Python 3.9+ |
| **Ingest API** | `ingest/` | Python 3.11+, Postgres 14+, Redis (for the classifier worker) |
| **Web viewer** | `web/` | Node 22+, an Auth.js sign-in (Google OAuth, or a dev password login) |

The viewer talks to the ingest API with a shared **service token**; your agents talk to the ingest API with a
**project API key** (`AGENTREPLAY_API_KEY`). Point the SDK at your own API with `AGENTREPLAY_ENDPOINT`.

!!! info "Licensing"
    `ingest/` and `web/` are source-available under their own `LICENSE` files. Check them before you deploy commercially.

## Run everything locally

```bash
git clone https://github.com/ritankarsaha/AgentReplay.git
cd AgentReplay
python -m venv .venv && source .venv/bin/activate
```

### 1. Postgres and Redis

Any Postgres works. For local development:

```bash
docker run -p 5432:5432 -e POSTGRES_USER=agentreplay \
  -e POSTGRES_PASSWORD=agentreplay -e POSTGRES_DB=agentreplay postgres:16
docker run -p 6379:6379 redis:7
```

### 2. Ingest API

```bash
pip install . "./ingest[dev]"
cp ingest/.env.example ingest/.env
cd ingest
uvicorn app.main:app --port 8000
```

With `AGENTREPLAY_INGEST_ENVIRONMENT=development` (the example default) the tables are created on startup. In production, run the migrations
with `alembic upgrade head` from `ingest/` instead. To run the classifier worker in a second terminal (also from `ingest/`):

```bash
celery -A app.celery_app worker --loglevel=info
```

Check it is up with `curl http://localhost:8000/healthz`. Interactive API docs are served at `http://localhost:8000/docs`.

### 3. Web viewer

```bash
cd web
cp .env.example .env.local
npm ci
npm run dev
```

Set these in `web/.env.local`:

| Variable | Meaning |
|---|---|
| `INGEST_API_URL` | Base URL of your ingest API, for example `http://localhost:8000`. |
| `INGEST_SERVICE_TOKEN` | Must equal the API's `AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN`. Generate one with `openssl rand -base64 32`. |
| `AUTH_SECRET` | Random secret for Auth.js (`npx auth secret`). |
| `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` | Google OAuth client. The redirect URI must be `<your-origin>/api/auth/callback/google`. |
| `AUTH_ALLOWED_EMAILS` | Optional allow-list. **Unset means open sign-up.** |
| `AUTH_DEV_LOGIN_EMAIL`, `AUTH_DEV_LOGIN_PASSWORD` | Local development only: password login without Google OAuth. Ignored in production. |

### 4. Point the SDK at it

```bash
export AGENTREPLAY_ENDPOINT=http://localhost:8000
export AGENTREPLAY_API_KEY=ar_...     # create a project in your viewer and copy its key
agentreplay doctor
```

## Configuration reference (ingest)

Every ingest variable is prefixed `AGENTREPLAY_INGEST_`. See [`ingest/.env.example`](https://github.com/ritankarsaha/AgentReplay/blob/main/ingest/.env.example) for the full list.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local Postgres | Async SQLAlchemy URL. Percent-encode the password. |
| `ENVIRONMENT` | `development` | In `development` the schema is created on startup. |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma-separated browser origins (your viewer URL). |
| `REDIS_URL` | `redis://localhost:6379/0` | Celery broker and result backend. |
| `VIEWER_SERVICE_TOKEN` | unset | Shared secret with the viewer. Unset means the viewer cannot act for users. |
| `MAX_REQUEST_BYTES` | `5000000` | Maximum request body. |
| `MAX_SPANS_PER_BATCH` | `1000` | Maximum spans per request. |
| `INGEST_RATE_LIMIT_PER_MIN` | `600` | Ingest requests per minute (per process). |
| `LLM_RATE_LIMIT_PER_HOUR` | `30` | LLM-backed actions per hour, per project. |
| `MAX_PROJECTS_PER_USER` | `5` | Projects per account. |
| `CLASSIFIER_BACKEND` | `sonnet` | `sonnet`, `nim` or `meta`. With no key for the chosen backend, classification is skipped rather than failing. |
| `ANTHROPIC_API_KEY` | unset | Needed for the `sonnet` classifier and test generation. |

## Deploying to production

The production checklist (secrets, the irreversible API-key hashing migration, deploy order, publishing the SDK and known
operational limits) is in the [Operator checklist](self-hosting-and-launch.md). Two things to know up front:

- Rate limits are in-process: with N machines the effective limit is N times the configured one.
- LLM-backed features (classification, test generation) cost money per call. The per-project hourly cap is the only brake.
