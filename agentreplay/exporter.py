from __future__ import annotations

import atexit
import json
import math
import sys
import threading
from typing import List, Optional

import httpx

from .collector import SpanCollector, get_collector
from .config import Config
from .exceptions import ConfigurationError
from .span import Span

DEFAULT_FLUSH_INTERVAL = 5.0  # seconds
DEFAULT_MAX_BATCH_SIZE = 100
MAX_SPAN_BYTES = 1_000_000
DEFAULT_MAX_BODY_SIZE_BYTES = 5_000_000

SPANS_PATH = "/v1/spans"


def _build_client(config: Config) -> httpx.Client:
    return httpx.Client(base_url=config.endpoint, timeout=5.0)


def validate_exporter_config(
    flush_interval: float = DEFAULT_FLUSH_INTERVAL,
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
    max_body_size_bytes: int = DEFAULT_MAX_BODY_SIZE_BYTES,
) -> None:
    """Validate exporter timing and batching settings before creating an exporter."""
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
    if (
        isinstance(max_body_size_bytes, bool)
        or not isinstance(max_body_size_bytes, int)
        or max_body_size_bytes < 1
    ):
        raise ConfigurationError(
            "max_body_size_bytes must be a positive integer (>= 1), "
            f"got {max_body_size_bytes!r}"
        )


def _build_request_body(config: Config, spans: List[Span]) -> bytes:
    """Serialize the complete request, including its envelope, to UTF-8 bytes."""
    body_dict = {
        "agent_version": config.agent_version,
        "framework": config.framework,
        "spans": [span.to_dict() for span in spans],
    }
    if config.project_id:
        body_dict["project_id"] = config.project_id
    return json.dumps(body_dict, default=str).encode("utf-8")


class BackgroundExporter:
    """Drains the SpanCollector and POSTs size-limited batches to the ingest API.

    Best-effort: a batch that fails to send (network error or 4xx/5xx) is
    logged to stderr and dropped — there is no on-disk retry queue in v1.
    """

    def __init__(
        self,
        config: Config,
        collector: Optional[SpanCollector] = None,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        client: Optional[httpx.Client] = None,
        max_body_size_bytes: int = DEFAULT_MAX_BODY_SIZE_BYTES,
    ) -> None:
        validate_exporter_config(
            flush_interval=flush_interval,
            max_batch_size=max_batch_size,
            max_body_size_bytes=max_body_size_bytes,
        )
        self._config = config
        self._collector = collector or get_collector()
        self._flush_interval = flush_interval
        self._max_batch_size = max_batch_size
        self._max_body_size_bytes = max_body_size_bytes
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
        """Drain buffered spans and send batches within the encoded body-size limit."""
        while True:
            spans = self._collector.drain(self._max_batch_size)
            if not spans:
                return

            batch: List[Span] = []
            for span in spans:
                span_size = len(
                    json.dumps(span.to_dict(), default=str).encode("utf-8")
                )
                if span_size > MAX_SPAN_BYTES:
                    print(
                        f"agentreplay: dropping oversized span {span.id} "
                        f"({span_size} bytes > {MAX_SPAN_BYTES})",
                        file=sys.stderr,
                    )
                    continue

                candidate = batch + [span]
                candidate_body = _build_request_body(self._config, candidate)
                if len(candidate_body) <= self._max_body_size_bytes:
                    batch.append(span)
                    continue

                # Send the current batch before considering this span alone.
                if batch:
                    self._send_batch(batch)
                    batch = []

                single_body = _build_request_body(self._config, [span])
                if len(single_body) > self._max_body_size_bytes:
                    print(
                        f"agentreplay: dropping span {span.id}; its request body "
                        f"({len(single_body)} bytes) exceeds the "
                        f"{self._max_body_size_bytes}-byte limit",
                        file=sys.stderr,
                    )
                    continue

                batch.append(span)

            if batch:
                self._send_batch(batch)

            if len(spans) < self._max_batch_size:
                return

    def shutdown(self) -> None:
        """Stop the background thread, flush remaining spans, and close the client."""
        if self._thread is not None:
            self._stop_event.set()
            self._thread.join(timeout=self._flush_interval + 1.0)
            self._thread = None
            atexit.unregister(self.shutdown)
        self.flush()
        self._client.close()

    def _send_batch(self, spans: List[Span]) -> None:
        if not spans:
            return

        payload_spans = []
        for span in spans:
            data = span.to_dict()
            size = len(json.dumps(data, default=str).encode("utf-8"))
            if size > MAX_SPAN_BYTES:
                print(
                    f"agentreplay: dropping oversized span {span.id} "
                    f"({size} bytes > {MAX_SPAN_BYTES})",
                    file=sys.stderr,
                )
                continue
            payload_spans.append(span)

        if not payload_spans:
            return

        body = _build_request_body(self._config, payload_spans)
        # Final guard: never send a request that exceeds the configured limit.
        if len(body) > self._max_body_size_bytes:
            print(
                f"agentreplay: refusing to send request ({len(body)} bytes) "
                f"above the {self._max_body_size_bytes}-byte limit",
                file=sys.stderr,
            )
            return

        try:
            response = self._client.post(
                SPANS_PATH,
                content=body,
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Content-Type": "application/json",
                },
            )
            if response.status_code >= 400:
                print(
                    f"agentreplay: ingest returned {response.status_code} for "
                    f"{len(payload_spans)} span(s): {response.text[:200]}",
                    file=sys.stderr,
                )
                if response.status_code == 401 and not self._warned_auth:
                    self._warned_auth = True
                    print(
                        "agentreplay: the API key was rejected -- check AGENTREPLAY_API_KEY, "
                        "or run `agentreplay doctor` to diagnose your setup.",
                        file=sys.stderr,
                    )
        except httpx.HTTPError as exc:
            print(
                f"agentreplay: failed to export {len(payload_spans)} span(s): {exc}",
                file=sys.stderr,
            )
