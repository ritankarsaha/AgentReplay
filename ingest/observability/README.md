# Ingest Service Observability

This directory contains monitoring assets for the AgentReplay ingest service (`#146`).

## Endpoints

- `GET /healthz` — Lightweight liveness probe (`{"status": "ok"}`).
- `GET /readyz` — Readiness probe checking both the database (`SELECT 1`) and the Redis/Celery broker (`PING` + `LLEN celery`). Returns `200` when all checks pass or `503` when any dependency is unhealthy.
- `GET /metrics` — Prometheus text format (`0.0.4`) exposition.

## Metrics

- `agentreplay_http_requests_total{method,route,status}` (counter)
- `agentreplay_http_request_duration_seconds{method,route}` (histogram)
- `agentreplay_spans_ingested_total` (counter)
- `agentreplay_spans_dropped_total{reason}` (counter: `batch_too_large`, `rate_limited`, `project_mismatch`, `foreign_run`)
- `agentreplay_celery_tasks_total{task,outcome}` (counter: `enqueued`, `succeeded`, `failed`, `enqueue_error`)
- `agentreplay_celery_queue_depth{queue}` (gauge, updated on `/readyz` scrapes)

## Structured Logging & Redaction

`RequestContextMiddleware` emits single-line JSON logs with `timestamp`, `level`, `logger`, `event`, `request_id`, `method`, `route`, `status`, and `duration_ms`. Customer payload fields (`input`, `output`, `body`, `payload`, `spans`, `messages`, `prompt`, `response`) and auth secrets (`authorization`, `api_key`, `token`, `secret`, `password`, `headers`, `cookie`) are stripped by `sanitize_log_fields()`.

Every HTTP response echoes an `X-Request-ID` header (sanitized from the incoming header or generated as a UUID4 hex string).

## Dashboards & Alerts

- `grafana-dashboard.json` — Golden signals dashboard (traffic, errors, p50/p95/p99 latency, span throughput/drops, Celery queue depth & outcomes).
- `prometheus-alerts.yml` — Alert rules for 5xx spikes, p95 latency, dropped spans, failing `/readyz`, queue backlog, and Celery task failures.
