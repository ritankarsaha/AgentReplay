from __future__ import annotations

import json
import logging

from app.observability import JsonLogFormatter


async def test_health_response_echoes_request_id(client):
    response = await client.get("/healthz", headers={"X-Request-ID": "game-day-check-17"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "game-day-check-17"
    assert response.json() == {"status": "ok"}


async def test_metrics_endpoint_exposes_ingest_metrics(client):
    response = await client.get("/metrics")

    assert response.status_code == 200
    assert "agentreplay_ingest_http_requests_total" in response.text
    assert "agentreplay_ingest_spans_accepted_total" in response.text
    assert "agentreplay_ingest_celery_queue_depth" in response.text


def test_json_request_logs_do_not_include_payload_fields():
    record = logging.LogRecord(
        "agentreplay.ingest", logging.INFO, __file__, 10, "request handled", (), None
    )
    record.request_id = "req-123"
    record.method = "POST"
    record.route = "/v1/spans"
    record.status_code = 202
    record.duration_ms = 12.5
    record.request_body = "customer prompt that must stay private"

    output = JsonLogFormatter().format(record)
    parsed = json.loads(output)

    assert parsed["request_id"] == "req-123"
    assert "request_body" not in parsed
    assert "customer prompt" not in output
