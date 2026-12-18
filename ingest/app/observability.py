"""Request metrics, tracing and payload-safe structured logs for ingest."""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid

from fastapi import FastAPI, Request
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.responses import Response

from .config import get_settings

REQUESTS = Counter("agentreplay_ingest_http_requests_total", "HTTP requests handled.", ("method", "route", "status"))
REQUEST_LATENCY = Histogram("agentreplay_ingest_http_request_duration_seconds", "HTTP request duration.", ("method", "route"))
SPANS_ACCEPTED = Counter("agentreplay_ingest_spans_accepted_total", "Span records accepted.")
SPANS_DROPPED = Counter("agentreplay_ingest_spans_dropped_total", "Span records not accepted.")
CLASSIFICATION_TASKS = Counter("agentreplay_ingest_classification_tasks_total", "Classification task outcomes.", ("outcome",))
CELERY_QUEUE_DEPTH = Gauge("agentreplay_ingest_celery_queue_depth", "Default Celery queue depth; -1 means unavailable.")

logger = logging.getLogger("agentreplay.ingest")


class JsonLogFormatter(logging.Formatter):
    """Format request metadata only. Never serialise request or response bodies."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("request_id", "method", "route", "status_code", "duration_ms"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


def configure_logging() -> None:
    if any(getattr(handler, "_agentreplay_json", False) for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    handler._agentreplay_json = True
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def configure_tracing() -> None:
    """Create local spans and export them when an OTLP endpoint is configured."""
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.warning("OpenTelemetry SDK unavailable; tracing is disabled")
        return

    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return
    provider = TracerProvider(resource=Resource.create({"service.name": "agentreplay-ingest"}))
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        except ImportError:
            logger.warning("OTLP exporter unavailable; traces will not be exported")
    trace.set_tracer_provider(provider)


def install_observability(app: FastAPI) -> None:
    configure_logging()
    configure_tracing()

    @app.middleware("http")
    async def observe_request(request: Request, call_next):
        supplied_id = request.headers.get("X-Request-ID", "")
        request_id = supplied_id if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", supplied_id) else str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()
        status_code = 500
        route = "unmatched"
        tracer = trace.get_tracer("agentreplay.ingest")
        try:
            with tracer.start_as_current_span("http.server") as span:
                span.set_attribute("http.request.method", request.method)
                try:
                    response = await call_next(request)
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR))
                    raise
                status_code = response.status_code
                route = getattr(request.scope.get("route"), "path", "unmatched")
                span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500:
                    span.set_status(Status(StatusCode.ERROR))
        finally:
            elapsed = time.perf_counter() - started
            route = getattr(request.scope.get("route"), "path", route)
            if route != "/metrics":
                REQUESTS.labels(request.method, route, str(status_code)).inc()
                REQUEST_LATENCY.labels(request.method, route).observe(elapsed)
            logger.info("request handled", extra={
                "request_id": request_id, "method": request.method, "route": route,
                "status_code": status_code, "duration_ms": round(elapsed * 1000, 2),
            })
        response.headers["X-Request-ID"] = request_id
        return response

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        try:
            import redis
            client = redis.Redis.from_url(
                get_settings().redis_url, socket_connect_timeout=0.25, socket_timeout=0.25
            )
            CELERY_QUEUE_DEPTH.set(client.llen("celery"))
            client.close()
        except Exception:
            CELERY_QUEUE_DEPTH.set(-1)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
