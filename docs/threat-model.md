# Threat model: ingest API and web viewer

Status: initial version, tracks issue #137. Scope: `ingest/` (multi-tenant API)
and its use by `web/` (OAuth viewer). Derived from reading the routers and
`ingest/app/deps.py`; re-verify when auth code changes.

## 1. Assets

| Asset | Why it matters |
|---|---|
| Runs, spans, incidents, regression cases, model runs | Can contain prompts, tool outputs and customer data |
| Blobs (evidence attachments) | Arbitrary uploaded content, stored per project |
| Project API keys | Write access to one tenant (stored as SHA-256 hashes, shown once) |
| Viewer service token | Lets the viewer act on behalf of any signed-in user |
| Share tokens for public incidents | Grant unauthenticated read of one incident |
| Tenant isolation | Project A must never read or modify project B's data |

## 2. Authentication paths

1. **SDK / API key**: `Authorization: Bearer <api key>`. `get_current_project`
   resolves the key to exactly one project. Routers then filter by
   `project_id == project.id`.
2. **Viewer service token**: the web viewer sends a shared service token plus
   `X-Viewer-Email` (verified by Auth.js) and `X-Project-Id`.
   `authorize_project` checks the email is the owner or a member (and a role
   for writes) before the project is returned.
3. **Viewer-only routes** (`/v1/account/*`, `/v1/auth-events`,
   `/v1/public/*`): require the viewer service token (`get_viewer_user` /
   `require_viewer_service`).

## 3. Trust boundaries

1. Internet -> ingest API: untrusted input, authenticated by API key or viewer
   service token.
2. Browser -> web viewer: untrusted, authenticated by OAuth (Auth.js).
3. Web viewer -> ingest API: the viewer vouches for the user's email. The
   ingest API trusts `X-Viewer-Email` **only** when the request carries the
   viewer service token.
4. Ingest API -> database: every project-scoped query must carry the
   authenticated project id.
5. Ingest API -> Celery workers: background tasks run outside the request
   auth context.

## 4. Abuse cases and mitigations

| # | Abuse case | Mitigation in code | Test |
|---|---|---|---|
| A1 | Cross-tenant read/write with a valid key for another project | Queries filter on `project_id == project.id`; run lookups use `get_run_with_spans(project_id=...)` | `test_security_negative.py` |
| A2 | IDOR: request another tenant's run/incident/case/agent/token/blob id | Lookups are scoped by project; foreign and missing ids both return 404. Blobs are keyed by `(project_id, sha256)` | `test_unknown_ids_return_404`, `test_blob_is_not_readable_across_projects` |
| A3 | Forged `X-Viewer-Email` / `X-Project-Id` without the service token | Headers are only honoured with the viewer service token; API keys and missing tokens are rejected | `test_api_key_plus_spoofed_viewer_header_is_rejected`, `test_viewer_token_without_identity_headers_is_rejected` |
| A4 | A real user asks for a project they do not belong to | `authorize_project` checks owner/membership (and write role) | `test_non_member_viewer_cannot_read_project`, `test_non_member_cannot_use_account_routes` |
| A5 | Span batch claims a different `project_id`, or reuses another project's run ids | Body `project_id` must match the authenticated project; ingest rejects run ids owned by another project | `test_span_batch_with_foreign_project_id_is_rejected` |
| A6 | Malformed or oversized bodies | Pydantic validation and request limits (`limits.py`) | `test_malformed_json_is_client_error`, `test_oversized_body_is_rejected` |
| A7 | Stolen API key | Hashed at rest, shown once, rotate-key endpoint (owner/write role) | (not tested here) |
| A8 | Sensitive data in traces | Client-side `redact=` hook (field-name based, not free-text) | n/a |

## 5. Points to review (not yet covered)

- `crud.py` contains a run lookup that is **not** project-scoped (documented
  as intended for the Celery worker). It must never be reachable from a router.
- The viewer service token is a single shared secret that can act as any
  viewer email. Protect it like a root credential and rotate on suspicion.
- Public share tokens: confirm tokens are unguessable and revocation works
  (`DELETE /v1/incidents/{id}/share`).

## 6. Follow-up work (tracked under #137)

SSRF review of server-side fetches, dependency and container image scanning
in CI, fuzzing the span/ingest schema, and a disclosure-process drill.

See [SECURITY.md](../SECURITY.md) for reporting.
