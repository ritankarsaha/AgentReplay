"""Opaque cursor pagination helpers (keyset encoding, validation, and deprecation headers)."""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Any, Optional, Tuple

from fastapi import HTTPException, Response, status

CURSOR_VERSION = 1


class CursorError(ValueError):
    """Raised when a pagination cursor is malformed or targets the wrong resource."""


def aware_utc(value: datetime) -> datetime:
    """Normalize naive (SQLite) or aware (Postgres) timestamps to UTC-aware datetimes."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _b64_encode(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(cursor: str) -> dict[str, Any]:
    if not cursor or len(cursor) > 512:
        raise CursorError("Invalid pagination cursor")
    padded = cursor + ("=" * (-len(cursor) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise CursorError("Invalid pagination cursor") from exc
    if not isinstance(data, dict) or data.get("v") != CURSOR_VERSION:
        raise CursorError("Invalid pagination cursor")
    return data


def encode_ts_cursor(kind: str, ts: datetime, row_id: str) -> str:
    """Encode a `(timestamp, id)` keyset cursor for stable pagination."""
    return _b64_encode({"v": CURSOR_VERSION, "t": kind, "ts": aware_utc(ts).isoformat(), "id": row_id})


def decode_ts_cursor(cursor: str, kind: str) -> Tuple[datetime, str]:
    """Decode and validate a `(timestamp, id)` cursor for `kind`."""
    data = _b64_decode(cursor)
    if data.get("t") != kind:
        raise CursorError("Cursor does not match this endpoint")
    ts_raw = data.get("ts")
    row_id = data.get("id")
    if not isinstance(ts_raw, str) or not isinstance(row_id, str) or not row_id:
        raise CursorError("Invalid pagination cursor")
    try:
        ts = aware_utc(datetime.fromisoformat(ts_raw.replace("Z", "+00:00")))
    except ValueError as exc:
        raise CursorError("Invalid pagination cursor") from exc
    return ts, row_id


def encode_str_cursor(kind: str, key: str, row_id: str) -> str:
    """Encode a `(string_key, id)` keyset cursor (e.g. `(type, id)` for filings)."""
    return _b64_encode({"v": CURSOR_VERSION, "t": kind, "k": key, "id": row_id})


def decode_str_cursor(cursor: str, kind: str) -> Tuple[str, str]:
    """Decode and validate a `(string_key, id)` cursor for `kind`."""
    data = _b64_decode(cursor)
    if data.get("t") != kind:
        raise CursorError("Cursor does not match this endpoint")
    key = data.get("k")
    row_id = data.get("id")
    if not isinstance(key, str) or not isinstance(row_id, str) or not row_id:
        raise CursorError("Invalid pagination cursor")
    return key, row_id


def parse_ts_cursor_or_400(cursor: Optional[str], kind: str) -> Optional[Tuple[datetime, str]]:
    """Return `None` for initial page (`None` or `""`), or decode and raise 400 on bad input."""
    if cursor is None or cursor == "":
        return None
    try:
        return decode_ts_cursor(cursor, kind)
    except CursorError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def parse_str_cursor_or_400(cursor: Optional[str], kind: str) -> Optional[Tuple[str, str]]:
    """Return `None` for initial page (`None` or `""`), or decode and raise 400 on bad input."""
    if cursor is None or cursor == "":
        return None
    try:
        return decode_str_cursor(cursor, kind)
    except CursorError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def mark_deprecated_list(response: Response, path: str) -> None:
    """Signal to legacy callers that un-enveloped list responses are deprecated."""
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = f'<{path}?envelope=true>; rel="successor-version"'
