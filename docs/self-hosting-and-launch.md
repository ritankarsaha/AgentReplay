# Operator guide: self-hosting AgentReplay

This guide describes the current deployment shape and the security controls an
operator should put around it. It is not a turnkey air-gapped installer: the
viewer and ingest service currently deploy separately, and the database is
external. Validate the exact commands and infrastructure against your
environment before production use.

## 1. Deployment topology and network policy

The viewer is a Next.js server application; the ingest API and worker are
separate services. The viewer makes server-side requests to ingest using a
service token and forwards the authenticated user's email as the viewer
identity. The browser must never receive either the service token or database
credentials.

- Put the viewer and ingest API behind TLS termination. Redirect HTTP to HTTPS
  and enable HSTS at the trusted ingress/load balancer.
- Allow public ingress only to the viewer and the required ingest API routes.
  Do not expose the database, migration tooling, or worker to the public
  internet.
- Restrict the worker's egress to the database and explicitly required model
  provider endpoints. Restrict ingest egress according to enabled integrations.
- Use private networking between viewer, ingest, worker, and database where
  available. Configure trusted-proxy headers only at the edge you control.
- Set request-size, connection, and rate limits at the edge as well as in the
  application; in-process rate limits are not shared between replicas.

## 2. Authentication and authorization boundary

The viewer currently supports Google OAuth. `AUTH_ALLOWED_EMAILS` is an
optional comma-separated allowlist; it is suitable for a small private
deployment, not organization/domain-based SSO. There is no SAML provider,
OIDC tenant discovery, SCIM/group synchronization, or organization/role model
in this release. Do not treat an email domain check as authorization or as a
replacement for tenant membership checks. The organizations and roles model
must be in place before identity-provider groups can safely map to project
roles.

For a private installation, configure `AUTH_ALLOWED_EMAILS` with individual
addresses, keep local credential login disabled in production, and restrict
`AUTH_ADMIN_EMAILS` to the smallest operator set. Configure Google OAuth's
authorized redirect URI to the exact public origin's
`/api/auth/callback/google` endpoint. Use a unique `AUTH_SECRET` per
environment. Rotate it deliberately: existing sessions will be invalidated.

For enterprise SSO, put an identity-aware proxy in front of the viewer only if
it strips client-supplied identity headers and injects verified identity from a
trusted authentication flow. The application must independently validate that
identity and enforce project membership; a proxy header alone is not a safe
tenant boundary. Validate this design with your security team before use.

## 3. Secrets

Generate a unique high-entropy token for each environment:

```bash
openssl rand -base64 32
```

| Where | Variable |
|---|---|
| Ingest API + worker | `AGENTREPLAY_INGEST_VIEWER_SERVICE_TOKEN` |
| Viewer server | `INGEST_SERVICE_TOKEN` (same value as ingest) |
| Viewer server | `AUTH_SECRET` |
| Viewer server | `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET` |
| Viewer server | `AUTH_ALLOWED_EMAILS` (recommended for private installs) |
| Viewer server | `AUTH_ADMIN_EMAILS` (minimal operator set) |
| Viewer server | `INGEST_API_URL` (private API URL where possible) |
| Viewer browser config | `NEXT_PUBLIC_AGENTREPLAY_ENDPOINT` (optional display-only URL) |

Store secrets in your deployment platform's secret manager, not in source,
image layers, build arguments, or checked-in environment files. Scope access to
the deployment identity, audit access, and rotate credentials after suspected
exposure. Never prefix a secret with `NEXT_PUBLIC_`.

## Database migration (irreversible with data intact)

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

## 5. Deploy order and upgrade/rollback

1. Review the migration SQL and release notes; take and verify a restorable
   database backup.
2. Apply the migration using the procedure in the section above.
3. Deploy the ingest API and worker from the same release. For the current Fly
   configuration, run `flyctl deploy --config ingest/fly.toml --dockerfile
   ingest/Dockerfile .` from the repository root.
4. Deploy the viewer from the same release and set its server-only secrets.
   Deploy ingest first when the viewer depends on newly added API endpoints.
5. Run a smoke check: sign in, list only the expected user's projects, perform
   a read-only run view, and confirm API/worker health and logs.

Keep the previous application image/revision available until smoke checks pass.
If an application deployment fails, roll back the viewer and ingest together
to the previous compatible release. Database downgrades are not automatically
safe: inspect the specific migration, preserve the backup, and restore or use a
forward-fix when a migration is destructive. Do not roll application code back
across a schema change unless that older version is known to support the new
schema.

Before each upgrade, record the release identifier, migration revision, and
backup location. Afterward, verify login, tenant scoping, write paths, worker
processing, and error rates. Keep a tested restore procedure and periodically
perform a restore drill.

## 6. Air-gapped and restricted-network deployments

The repository does not currently provide an offline installation bundle.
An air-gapped operator must build and scan images in a connected staging
environment, transfer signed images and pinned dependencies through an
approved process, and mirror every required package and container registry.
Google OAuth and hosted model-provider features require external connectivity;
disable those integrations or provide approved internal equivalents. Verify
that telemetry, update checks, and outbound calls comply with local policy
before deployment.

## 7. Publish the SDK to PyPI

```bash
python -m pip install build twine
python -m build            # dist/agentreplay-0.1.0*.whl + .tar.gz
twine check dist/*
twine upload dist/*        # irreversible: a version can never be re-uploaded
```

The `agentreplay` name must be available on PyPI -- check before you build
anything around it. Until published, `pip install agentreplay` in the docs and
dashboard will fail.

## 8. Known operational limits

- Rate limits are in-process: with N Fly machines the real limit is N x the
  configured one. Move the counters to Redis if you need exact limits.
- Open signup (any Google account) is on unless `AUTH_ALLOWED_EMAILS` is set.
  Set it for a private beta.
- Supabase free tier auto-pauses after inactivity and takes every route down;
  use a paid plan for a public service.
- LLM-backed features (classification, test generation) cost you money per
  call; the per-project hourly cap is the only brake.

This guide has not been reviewed by an external operator. Treat it as a
starting point for a deployment-specific security review, not as a certification
or guarantee of hardened operation.
