from __future__ import annotations

import atexit
import json
import sys
import threading
from typing import List, Optional

import httpx

from .collector import SpanCollector, get_collector
from .config import Config
from .span import Span

DEFAULT_FLUSH_INTERVAL = 5.0  # seconds
DEFAULT_MAX_BATCH_SIZE = 100

SPANS_PATH = "/v1/spans"


def _build_client(config: Config) -> httpx.Client:
    return httpx.Client(base_url=config.endpoint, timeout=5.0)


def _calculate_batch_size(
    config, 
    max_body_size, 
    item_limit
) -> tuple[int, int]:
    """Return (count_limit, size_limit) for batching logic."""
    count_limit = min(1000, item_limit or 100)
    size_limit = max_body_size or 5_000_000
    return count_limit, size_limit


def _serialize_span(span):
    """Serialize span and return (json_string, byte_length)."""
    data = span.to_dict()
    serialized = json.dumps(data, default=str)
    byte_length = len(serialized.encode('utf-8'))
    return serialized, byte_length


def _build_batched_request(config, payload_spans):
    """Build the HTTP request body. Returns None if size exceeds limit."""
    body_dict = {
        "agent_version": config.agent_version,
        "framework": config.framework,
        "spans": payload_spans,
    }
    if config.project_id:
        body_dict["project_id"] = config.project_id
    return json.dumps(body_dict, default=str).encode('utf-8')


class BackgroundExporter:
    """Drains the SpanCollector and POSTs batches to the ingest API on a timer.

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
    ) -> None:
        self._config = config
        self._collector = collector or get_collector()
        self._flush_interval = flush_interval
        self._max_batch_size = max_batch_size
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
        """Drain and send everything currently buffered, in byte-sizes aware batches."""
        all_spans = []
        
        # Drain ALL available spans first (not limited by count only)
        batch = self._collector.drain(10_000)  # Large drain for initial batch
        while batch:
            all_spans.extend(batch)
            batch = self._collector.drain(10_000)  # Continue draining
        
        if not all_spans:
            return
            
        # Get config limits
        count_limit, max_body_size = _calculate_batch_size(
            self._config, 
            getattr(self._config, 'max_export_body_size_bytes', None),
            getattr(self._config, 'max_export_batch_item_bytes', None)
        )
        
        i = 0
        while i < len(all_spans):
            batch = []
            current_size = 0
            
            j = i
            while j < len(all_spans):
                serialized, span_size = _serialize_span(all_spans[j])
                
                # Check single span limit
                if span_size > max_body_size:
                    print(
                        f"agentreplay: dropping oversized span {all_spans[j].id} "
                        f"({span_size} bytes > {max_body_size})",
                        file=sys.stderr,
                    )
                    i = j + 1
                    break
                
                # Check cumulative batch size
                if current_size + span_size > max_body_size:
                    break
                    
                batch.append(all_spans[j])
                current_size += span_size
                j += 1
            
            if not batch:
                i += 1
                continue
                
            # Enforce count limit as final safety check
            batch = batch[:count_limit]
            
            self._send_batch(batch)
            i = j  # Continue from where we left off
        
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

    def _send_batch(self, spans: List[Span], max_body_size: int = None) -> None:
        payload_spans = []
        
        # First pass: serialize each span and track total size
        for span in spans:
            serialized, byte_len = _serialize_span(span)
            
            # Check individual span size limit
            item_limit = getattr(self._config, 'max_export_batch_item_bytes', 1_000_000)
            if max_body_size and byte_len > max_body_size:
                print(
                    f"agentreplay: dropping oversized span {span.id} "
                    f"({byte_len} bytes > limit)",
                    file=sys.stderr,
                )
                continue
            
            payload_spans.append((serialized, byte_len))
        
        if not payload_spans:
            return

        # Build request body
        body = _build_batched_request(self._config, [span[0] for span in payload_spans])
        
        if not body:
            return
            
        total_size = len(body)
        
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
