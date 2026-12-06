from __future__ import annotations

import atexit
import json
import math
import sys
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, List, Optional

import httpx

from .collector import SpanCollector, get_collector
from .config import Config
from .exceptions import ConfigurationError
from .span import Span

DEFAULT_FLUSH_INTERVAL = 5.0  # seconds
DEFAULT_MAX_BATCH_SIZE = 100
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_BACKOFF = 0.5
DEFAULT_MAX_BACKOFF = 10.0

MAX_SPAN_BYTES = 1_000_000

SPANS_PATH = "/v1/spans"


def _build_client(config: Config) -> httpx.Client:
    return httpx.Client(base_url=config.endpoint, timeout=5.0)


def validate_exporter_config(
    flush_interval: float = DEFAULT_FLUSH_INTERVAL,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_backoff: float = DEFAULT_BASE_BACKOFF,
    max_backoff: float = DEFAULT_MAX_BACKOFF,
) -> None:
    """Validate exporter timing and batching settings before creating an exporter.

    Raises ConfigurationError if batching, retry, or timing settings are
    outside their supported ranges.
    """
    if (
        isinstance(max_batch_size, bool)
        or not isinstance(max_batch_size, int)
        or max_batch_size < 1
    ):
        raise ConfigurationError(
            f"max_batch_size must be a positive integer (>= 1), got {max_batch_size!r}"
        )
    if (
        isinstance(flush_interval, bool)
        or not isinstance(flush_interval, (int, float))
        or (isinstance(flush_interval, float) and not math.isfinite(flush_interval))
        or flush_interval <= 0
    ):
        raise ConfigurationError(
            f"flush_interval must be a finite positive number (> 0), got {flush_interval!r}"
        )
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ConfigurationError(
            f"max_retries must be a non-negative integer (>= 0), got {max_retries!r}"
        )
    for name, value in (("base_backoff", base_backoff), ("max_backoff", max_backoff)):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ConfigurationError(
                f"{name} must be a finite non-negative number (>= 0), got {value!r}"
            )


class BackgroundExporter:
    """Drains the SpanCollector and POSTs batches to the ingest API on a timer.

    Best-effort: transient failures are retried a bounded number of times;
    batches that still fail are logged to stderr and dropped. There is no
    on-disk retry queue in v1.
    """

    def __init__(
        self,
        config: Config,
        collector: Optional[SpanCollector] = None,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        client: Optional[httpx.Client] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_backoff: float = DEFAULT_BASE_BACKOFF,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        validate_exporter_config(
            flush_interval=flush_interval,
            max_batch_size=max_batch_size,
            max_retries=max_retries,
            base_backoff=base_backoff,
            max_backoff=max_backoff,
        )
        self._config = config
        self._collector = collector or get_collector()
        self._flush_interval = flush_interval
        self._max_batch_size = max_batch_size
        self._max_retries = max_retries
        self._base_backoff = float(base_backoff)
        self._max_backoff = float(max_backoff)
        self._sleep = sleep_fn
        self._client = client or _build_client(config)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._warned_auth = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="agentreplay-exporter", daemon=True)
        self._thread.start()
        atexit.register(self.shutdown)

    def _run(self) -> None:
        # Event.wait() returns True as soon as stop_event is set, so
        # shutdown() doesn't have to wait out a full flush_interval.
        while not self._stop_event.wait(self._flush_interval):
            self.flush()

    def flush(self) -> None:
        """Drain and send everything currently buffered, in batches."""
        while True:
            batch = self._collector.drain(self._max_batch_size)
            if not batch:
                return
            self._send_batch(batch)
            if len(batch) < self._max_batch_size:
                return

    def shutdown(self) -> None:
        """Stop the background thread (if running), flush remaining spans, close the client."""
        if self._thread is not None:
            self._stop_event.set()
            self._thread.join(timeout=self._flush_interval + 1.0)
            self._thread = None
            atexit.unregister(self.shutdown)
        self.flush()
        self._client.close()

    def _send_batch(self, spans: List[Span]) -> None:
        payload_spans = []
        for span in spans:
            data = span.to_dict()
            size = len(json.dumps(data, default=str))
            if size > MAX_SPAN_BYTES:
                print(
                    f"agentreplay: dropping oversized span {span.id} "
                    f"({size} bytes > {MAX_SPAN_BYTES})",
                    file=sys.stderr,
                )
                continue
            payload_spans.append(data)

        if not payload_spans:
            return

        body_dict = {
            "agent_version": self._config.agent_version,
            "framework": self._config.framework,
            "spans": payload_spans,
        }
        if self._config.project_id:
            # Optional: the API key already identifies the project; if sent,
            # the server rejects a mismatch (catches a mis-pasted key early).
            body_dict["project_id"] = self._config.project_id
        body = json.dumps(body_dict, default=str).encode("utf-8")

        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.post(
                    SPANS_PATH,
                    content=body,
                    headers={
                        "Authorization": f"Bearer {self._config.api_key}",
                        "Content-Type": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                if attempt < self._max_retries:
                    self._sleep(self._backoff_delay(attempt))
                    continue
                print(
                    f"agentreplay: failed to export {len(payload_spans)} span(s) "
                    f"after {attempt + 1} attempt(s): {exc}",
                    file=sys.stderr,
                )
                return

            if response.status_code < 400:
                return

            retryable = (
                response.status_code in (408, 429) or response.status_code >= 500
            )
            if retryable and attempt < self._max_retries:
                delay = self._retry_after_delay(response.headers.get("Retry-After"))
                self._sleep(delay if delay is not None else self._backoff_delay(attempt))
                continue

            self._log_response_failure(response, len(payload_spans))
            return

    def _backoff_delay(self, retry_index: int) -> float:
        return min(self._max_backoff, self._base_backoff * (2**retry_index))

    def _retry_after_delay(self, value: Optional[str]) -> Optional[float]:
        if not value:
            return None
        try:
            delay = float(value)
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return None
        if not math.isfinite(delay):
            return None
        return min(self._max_backoff, max(0.0, delay))

    def _log_response_failure(self, response: httpx.Response, span_count: int) -> None:
        print(
            f"agentreplay: ingest returned {response.status_code} for "
            f"{span_count} span(s): {response.text[:200]}",
            file=sys.stderr,
        )
        if response.status_code == 401 and not self._warned_auth:
            self._warned_auth = True
            print(
                "agentreplay: the API key was rejected -- check AGENTREPLAY_API_KEY, "
                "or run `agentreplay doctor` to diagnose your setup.",
                file=sys.stderr,
            )
