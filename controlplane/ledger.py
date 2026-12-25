"""Spend ledger for live model calls. Cassette hits never record, so a replayed run costs nothing."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

try:
    import fcntl
except ImportError:
    fcntl = None

from controlplane.pricing import cost_usd

_purpose: ContextVar[str] = ContextVar("ledger_purpose", default="other")


@contextmanager
def _file_lock(handle: Any, *, shared: bool = False) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    fcntl.flock(handle.fileno(), mode)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True)
class Entry:
    purpose: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Optional[float]
    at: str
    idempotency_key: Optional[str] = None


class Ledger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: List[Entry] = []
        self._seen_keys: Dict[str, Entry] = {}
        self._path: Optional[Path] = None

    def configure(self, path: Optional[str]) -> None:
        resolved = Path(path) if path else None
        disk_entries = load(str(resolved)) if resolved is not None else []
        with self._lock:
            self._path = resolved
            self._seen_keys = {
                entry.idempotency_key: entry
                for entry in self._entries
                if entry.idempotency_key is not None
            }
            for entry in disk_entries:
                if entry.idempotency_key is not None:
                    self._seen_keys.setdefault(entry.idempotency_key, entry)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()
            self._seen_keys.clear()

    def record(
        self,
        model: str,
        usage: Optional[dict],
        *,
        cost: Optional[float] = None,
        purpose: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Entry:
        usage = usage or {}
        key = idempotency_key or None
        with self._lock:
            if key is not None and key in self._seen_keys:
                return self._seen_keys[key]
            entry = Entry(
                purpose=purpose or _purpose.get(),
                model=model,
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                cost_usd=cost if cost is not None else cost_usd(model, usage),
                at=datetime.now(timezone.utc).isoformat(),
                idempotency_key=key,
            )
            if self._path is not None:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a+", encoding="utf-8") as handle:
                    with _file_lock(handle):
                        if key is not None:
                            handle.seek(0)
                            for line in handle:
                                stripped = line.strip()
                                if not stripped:
                                    continue
                                existing = Entry(**json.loads(stripped))
                                if existing.idempotency_key is not None:
                                    self._seen_keys.setdefault(existing.idempotency_key, existing)
                            if key in self._seen_keys:
                                return self._seen_keys[key]
                        payload = asdict(entry)
                        if payload.get("idempotency_key") is None:
                            payload.pop("idempotency_key", None)
                        handle.seek(0, os.SEEK_END)
                        handle.write(json.dumps(payload) + "\n")
                        handle.flush()
            self._entries.append(entry)
            if key is not None:
                self._seen_keys[key] = entry
        return entry

    @property
    def entries(self) -> List[Entry]:
        with self._lock:
            return list(self._entries)

    def summary(self) -> Dict[str, object]:
        entries = self.entries
        priced = [e.cost_usd for e in entries if e.cost_usd is not None]
        by_purpose: Dict[str, float] = {}
        for entry in entries:
            by_purpose[entry.purpose] = by_purpose.get(entry.purpose, 0.0) + (entry.cost_usd or 0.0)
        return {
            "calls": len(entries),
            "unpriced_calls": len(entries) - len(priced),
            "cost_usd": round(sum(priced), 6),
            "by_purpose": {k: round(v, 6) for k, v in sorted(by_purpose.items())},
        }


LEDGER = Ledger()


@contextmanager
def purpose(name: str) -> Iterator[None]:
    token = _purpose.set(name)
    try:
        yield
    finally:
        _purpose.reset(token)


def load(path: str) -> List[Entry]:
    file = Path(path)
    if not file.exists():
        return []
    with file.open("r", encoding="utf-8") as handle:
        with _file_lock(handle, shared=True):
            return [Entry(**json.loads(line)) for line in handle.read().splitlines() if line.strip()]
