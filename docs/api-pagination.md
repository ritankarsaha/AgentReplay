# Cursor Pagination & Envelope Deprecation

All list endpoints in the AgentReplay Ingest API support opaque, keyset cursor
pagination backed by composite database indexes so paging remains stable under
concurrent inserts.

## Request parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | `int` | `50` (`100` on regression cases, `500` on model runs) | Maximum items per page. |
| `cursor` | `string \| null` | `null` | Opaque cursor returned by the previous page's `next_cursor`. Passing `cursor` automatically selects the new response envelope. |
| `envelope` | `bool` | `false` | Set `envelope=true` on the first request (without `cursor`) to opt into the `{"items", "next_cursor", "total_count"}` envelope. |
| `include_total` | `bool` | `false` | When using the envelope, include an exact `total_count` in the response. Recommended only on initial page loads. |

## Response envelope

When `envelope=true` or `cursor` is provided (always on `/v1/runs/{run_id}/spans`),
the endpoint returns:

```json
{
  "items": [...],
  "next_cursor": "eyJ0IjoicnVucyIs...",
  "total_count": 1240
}
```

- `items`: the page slice in stable sort order.
- `next_cursor`: opaque URL-safe cursor to pass as `?cursor=...` on the next
  request, or `null` when no further rows exist.
- `total_count`: populated when `include_total=true`, otherwise `null`.

Invalid, malformed, or cross-endpoint cursors return `400 Bad Request`.

## Paginated endpoints

| Endpoint | Stable ordering | Backing index |
|---|---|---|
| `GET /v1/runs` | `started_at DESC, id DESC` | `ix_runs_project_started_id` |
| `GET /v1/runs/{run_id}/spans` | `started_at ASC, id ASC` | `ix_spans_run_started_id` |
| `GET /v1/incidents` | `created_at DESC, id DESC` | `ix_incidents_project_created_id`, `ix_incidents_project_status_created_id` |
| `GET /v1/incidents/{incident_id}/filings` | `type ASC, id ASC` | `ix_filings_incident_type_id` |
| `GET /v1/model-runs` | `created_at DESC, id DESC` | `ix_model_runs_project_created_id`, `ix_model_runs_project_source_created_id` |
| `GET /v1/regression-cases` | `created_at DESC, id DESC` | `ix_regression_cases_project_created_id`, `ix_regression_cases_project_status_created_id` |
| `GET /v1/regression-cases/{case_id}/results` | `created_at DESC, id DESC` | `ix_test_results_case_created_id` |
| `GET /v1/auth-events` | `created_at DESC, id DESC` | `ix_login_events_created_id` |
| `GET /v1/agents/{agent_id}/trust/history` | `computed_at DESC, id DESC` | `ix_trust_scores_agent_computed_id` |

## Deprecation of un-enveloped list responses

For backwards compatibility, existing list endpoints still return their legacy
payloads (`{"runs": [...]}`, `{"cases": [...]}`, `{"results": [...]}`,
`{"events": [...]}`, or a bare JSON array `[...]` on `/v1/incidents`,
`/v1/incidents/{id}/filings`, `/v1/model-runs`, and `/v1/agents/{id}/trust/history`)
when neither `envelope=true` nor `cursor` is passed.

These un-enveloped responses are **deprecated** and include the HTTP headers:

```http
Deprecation: true
Link: </v1/runs?envelope=true>; rel="successor-version"
```

Clients should migrate by passing `?envelope=true` on the initial request and
following `next_cursor` until `null`. Legacy un-enveloped responses will be
removed in a future major API version.
