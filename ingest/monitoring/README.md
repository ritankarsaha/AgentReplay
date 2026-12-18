# Ingest monitoring

Prometheus scrapes the ingest API at `/metrics`. Import
`agentreplay-dashboard.json` into Grafana and load `alerts.yml` as a
Prometheus rule file.

The dashboard covers request rate and latency, accepted and unaccepted spans,
classification task outcomes, and Celery queue depth. A queue depth of `-1`
means Redis could not be queried.

The API emits JSON request logs with a request ID. Request and response bodies,
query strings, and span contents are never logged. Set
`OTEL_EXPORTER_OTLP_ENDPOINT` to enable OTLP trace export.

## Validate the rules

```sh
promtool check rules ingest/monitoring/alerts.yml
promtool test rules ingest/monitoring/alerts.test.yml
```

## Game-day check

In staging, generate controlled HTTP 5xx traffic until the error-rate alert
crosses its threshold. Confirm `IngestHighRequestErrorRate` enters firing state
in Prometheus, then restore the service. Do not inject failures into production.

## Health endpoints

- `/healthz` is liveness: it only confirms that the API process is running.
- `/readyz` is readiness: it performs bounded checks against PostgreSQL and
  Redis and returns HTTP 503 if either dependency is unavailable. Fly routes
  traffic using this endpoint.
