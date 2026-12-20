"""Observability primitives for the AgentReplay ingest service.

Provides three lightweight, zero-extra-dependency building blocks for #146:
- Request-scoped correlation IDs via ``contextvars`` and pure-ASGI middleware
- Structured JSON logging that explicitly excludes customer payload fields
- In-process Prometheus text-format (0.0.4) counters and histograms

Keeping this module dependency-free avoids bloating ``ingest/pyproject.toml``
and makes metrics/logging behavior trivial to unit test without external agents.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from starlette.types import ASGIApp, Receive, Scope, Send

request_id_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "agentreplay_request_id", default=None
)

# Fields that must never appear in structured logs (customer payloads / secrets).
FORBIDDEN_LOG_FIELDS = frozenset(
    {
        "input",
        "output",
        "body",
        "payload",
        "spans",
        "span",
        "messages",
        "prompt",
        "response",
        "authorization",
        "api_key",
        "apikey",
        "token",
        "secret",
        "password",
        "headers",
        "cookie",
    }
)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Standard HTTP latency buckets in seconds (1ms .. 10s).
DEFAULT_LATENCY_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

LOGGER_NAME = "agentreplay.ingest"
logger = logging.getLogger(LOGGER_NAME)


def sanitize_request_id(raw: Optional[str]) -> str:
    """Return a safe correlation ID, or generate a new UUID4 hex if invalid."""
    if raw and _SAFE_REQUEST_ID_RE.match(raw.strip()):
        return raw.strip()
    return uuid.uuid4().hex


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape_label_value(v)}"' for k, v in labels)
    return f"{{{inner}}}"


class _CounterMetric:
    def __init__(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._lock = threading.Lock()
        self._values: dict[tuple[tuple[str, str], ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple((k, str(labels.get(k, ""))) for k in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def get(self, **labels: str) -> float:
        key = tuple((k, str(labels.get(k, ""))) for k in self.label_names)
        with self._lock:
            return self._values.get(key, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} counter",
        ]
        with self._lock:
            items = sorted(self._values.items())
        for labels, value in items:
            rendered_value = int(value) if value.is_integer() else value
            lines.append(f"{self.name}{_format_labels(labels)} {rendered_value}")
        return lines


class _GaugeMetric:
    def __init__(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._lock = threading.Lock()
        self._values: dict[tuple[tuple[str, str], ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        key = tuple((k, str(labels.get(k, ""))) for k in self.label_names)
        with self._lock:
            self._values[key] = value

    def get(self, **labels: str) -> Optional[float]:
        key = tuple((k, str(labels.get(k, ""))) for k in self.label_names)
        with self._lock:
            return self._values.get(key)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} gauge",
        ]
        with self._lock:
            items = sorted(self._values.items())
        for labels, value in items:
            rendered_value = int(value) if value.is_integer() else value
            lines.append(f"{self.name}{_format_labels(labels)} {rendered_value}")
        return lines


class _HistogramMetric:
    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_LATENCY_BUCKETS,
    ) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self.buckets = tuple(sorted(buckets))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[tuple[str, str], ...], list[int]] = {}
        self._counts: dict[tuple[tuple[str, str], ...], int] = {}
        self._sums: dict[tuple[tuple[str, str], ...], float] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = tuple((k, str(labels.get(k, ""))) for k in self.label_names)
        with self._lock:
            if key not in self._buckets:
                self._buckets[key] = [0] * len(self.buckets)
                self._counts[key] = 0
                self._sums[key] = 0.0
            counts = self._buckets[key]
            for idx, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[idx] += 1
            self._counts[key] += 1
            self._sums[key] += value

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._counts.clear()
            self._sums.clear()

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {self.help_text}",
            f"# TYPE {self.name} histogram",
        ]
        with self._lock:
            keys = sorted(self._buckets.keys())
            snapshot = [
                (k, list(self._buckets[k]), self._counts[k], self._sums[k]) for k in keys
            ]
        for labels, bucket_counts, count, total in snapshot:
            for bound, bcount in zip(self.buckets, bucket_counts):
                blabels = labels + (("le", f"{bound:g}"),)
                lines.append(f"{self.name}_bucket{_format_labels(blabels)} {bcount}")
            inf_labels = labels + (("le", "+Inf"),)
            lines.append(f"{self.name}_bucket{_format_labels(inf_labels)} {count}")
            lines.append(f"{self.name}_sum{_format_labels(labels)} {total:.6f}")
            lines.append(f"{self.name}_count{_format_labels(labels)} {count}")
        return lines


class MetricsRegistry:
    """Thread-safe container for ingest service Prometheus metrics."""

    def __init__(self) -> None:
        self.http_requests_total = _CounterMetric(
            "agentreplay_http_requests_total",
            "Total HTTP requests handled by the ingest service.",
            label_names=("method", "route", "status"),
        )
        self.http_request_duration_seconds = _HistogramMetric(
            "agentreplay_http_request_duration_seconds",
            "HTTP request latency distribution in seconds.",
            label_names=("method", "route"),
        )
        self.spans_ingested_total = _CounterMetric(
            "agentreplay_spans_ingested_total",
            "Total spans accepted and persisted by POST /v1/spans.",
        )
        self.spans_dropped_total = _CounterMetric(
            "agentreplay_spans_dropped_total",
            "Total spans rejected or dropped before persistence.",
            label_names=("reason",),
        )
        self.celery_tasks_total = _CounterMetric(
            "agentreplay_celery_tasks_total",
            "Total Celery background task events by task name and outcome.",
            label_names=("task", "outcome"),
        )
        self.celery_queue_depth = _GaugeMetric(
            "agentreplay_celery_queue_depth",
            "Observed depth of the default Celery broker queue.",
            label_names=("queue",),
        )

    def reset(self) -> None:
        self.http_requests_total.reset()
        self.http_request_duration_seconds.reset()
        self.spans_ingested_total.reset()
        self.spans_dropped_total.reset()
        self.celery_tasks_total.reset()
        self.celery_queue_depth.reset()

    def render_prometheus(self) -> str:
        sections = [
            self.http_requests_total.render(),
            self.http_request_duration_seconds.render(),
            self.spans_ingested_total.render(),
            self.spans_dropped_total.render(),
            self.celery_tasks_total.render(),
            self.celery_queue_depth.render(),
        ]
        return "\n".join(line for section in sections for line in section) + "\n"


metrics = MetricsRegistry()


def sanitize_log_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Drop keys that could contain customer payloads, prompts, or secrets."""
    return {
        k: v
        for k, v in fields.items()
        if isinstance(k, str) and k.lower() not in FORBIDDEN_LOG_FIELDS
    }


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON without customer payload keys."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = getattr(record, "request_id", None) or request_id_var.get()
        if req_id:
            payload["request_id"] = req_id

        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, Mapping):
            payload.update(sanitize_log_fields(extra_fields))

        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else "Exception"
        return json.dumps(payload, default=str, separators=(",", ":"))


def configure_logging(level: str = "INFO") -> None:
    """Attach the JSON formatter to the ingest logger (idempotent)."""
    ingest_logger = logging.getLogger(LOGGER_NAME)
    ingest_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(h.formatter, JsonLogFormatter) for h in ingest_logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        ingest_logger.addHandler(handler)
        ingest_logger.propagate = False


def log_event(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a structured JSON log event with forbidden payload fields removed."""
    safe_fields = sanitize_log_fields(fields)
    safe_fields["event"] = event
    logger.log(level, event, extra={"fields": safe_fields})


def _route_label(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


class RequestContextMiddleware:
    """Assigns X-Request-ID, records HTTP metrics, and logs structured access lines.

    Never logs request/response bodies, spans, query strings, or auth headers.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or ())
        incoming = headers.get(b"x-request-id")
        req_id = sanitize_request_id(incoming.decode("latin1") if incoming else None)
        token = request_id_var.set(req_id)

        method = scope.get("method", "UNKNOWN")
        status_code = 500
        start = time.perf_counter()

        async def send_with_request_id(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                raw_headers = list(message.get("headers") or ())
                raw_headers.append((b"x-request-id", req_id.encode("latin1")))
                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_s = max(0.0, time.perf_counter() - start)
            route = _route_label(scope)
            metrics.http_requests_total.inc(method=method, route=route, status=str(status_code))
            metrics.http_request_duration_seconds.observe(duration_s, method=method, route=route)
            log_event(
                "http_request",
                method=method,
                route=route,
                status=status_code,
                duration_ms=round(duration_s * 1000.0, 2),
                request_id=req_id,
            )
            request_id_var.reset(token)


def probe_redis_broker(redis_url: str, *, queue_name: str = "celery", timeout_s: float = 1.0) -> tuple[bool, Optional[int]]:
    """Ping the Redis broker and sample queue depth.

    Returns ``(is_healthy, queue_depth)``. Never raises so readiness probes
    and metrics scrapes remain safe even when Redis is unreachable.
    """
    try:
        import redis

        client = redis.from_url(
            redis_url,
            socket_connect_timeout=timeout_s,
            socket_timeout=timeout_s,
        )
        try:
            client.ping()
            depth = client.llen(queue_name)
            return True, int(depth)
        finally:
            client.close()
    except Exception:
        return False, None


BrokerProbe = Callable[[str], tuple[bool, Optional[int]]]
