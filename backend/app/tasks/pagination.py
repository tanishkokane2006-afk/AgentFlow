from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import re
from typing import Any
import uuid

_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_CURSOR_LEN = 512


class InvalidCursorError(ValueError):
    """Raised when a client-supplied pagination cursor is malformed or unsafe."""


def _normalize_cursor_timestamp(raw: Any) -> str:
    """Strictly parse an ISO-8601 timestamp and return a canonical UTC string.

    Prevents crafted timestamp strings containing PostgREST filter delimiters (',', '(', ')')
    from ever reaching .or_(...) query expressions.
    """
    if not isinstance(raw, str):
        raise InvalidCursorError("Invalid pagination cursor timestamp.")
    text = raw.strip()
    if not text or len(text) > 64:
        raise InvalidCursorError("Invalid pagination cursor timestamp.")
    # Reject any non-ISO characters early before fromisoformat().
    if any(ch in text for ch in (",", "(", ")", ";", " ", "\n", "\r", "\t", "'", '"')):
        raise InvalidCursorError("Invalid pagination cursor timestamp.")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidCursorError("Invalid pagination cursor timestamp.") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _decode_json_cursor(cursor: str, max_len: int = _MAX_CURSOR_LEN) -> dict[str, Any]:
    if not cursor or not isinstance(cursor, str) or len(cursor) > max_len:
        raise InvalidCursorError("Invalid pagination cursor.")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise InvalidCursorError("Invalid pagination cursor encoding.") from exc
    if not isinstance(data, dict):
        raise InvalidCursorError("Invalid pagination cursor format.")
    return data


def encode_task_cursor(created_at: str, task_id: str) -> str:
    payload = json.dumps({"created_at": str(created_at), "task_id": str(task_id)}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_task_cursor(cursor: str) -> tuple[str, str]:
    """Decode and strictly validate a keyset cursor for (created_at DESC, task_id DESC)."""
    data = _decode_json_cursor(cursor)
    created_at = _normalize_cursor_timestamp(data.get("created_at"))
    task_id = data.get("task_id")
    if not isinstance(task_id, str) or not _SAFE_TASK_ID_RE.fullmatch(task_id):
        raise InvalidCursorError("Invalid pagination cursor task ID.")
    return created_at, task_id


def encode_id_cursor(key: str, value: str | int) -> str:
    payload = json.dumps({key: value}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_int_cursor(cursor: str, key: str = "id") -> int:
    data = _decode_json_cursor(cursor, max_len=256)
    if key not in data:
        raise InvalidCursorError("Invalid pagination cursor.")
    val = data[key]
    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
        raise InvalidCursorError("Invalid pagination cursor ID.")
    return val


def encode_event_cursor(created_at: str, event_id: str) -> str:
    payload = json.dumps({"created_at": str(created_at), "event_id": str(event_id)}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_event_cursor(cursor: str) -> tuple[str, str]:
    """Decode and strictly validate a keyset cursor for task_events (created_at ASC, event_id ASC)."""
    data = _decode_json_cursor(cursor)
    created_at = _normalize_cursor_timestamp(data.get("created_at"))
    raw_event_id = data.get("event_id")
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        raise InvalidCursorError("Invalid pagination cursor event ID.")
    try:
        canonical_event_id = str(uuid.UUID(raw_event_id.strip()))
    except ValueError as exc:
        raise InvalidCursorError("Invalid pagination cursor event ID.") from exc
    return created_at, canonical_event_id


def slice_keyset_page(
    rows: list[dict[str, Any]],
    limit: int,
    cursor_fn,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """Given rows fetched with limit+1, return (items, next_cursor, has_more)."""
    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = cursor_fn(items[-1]) if (has_more and items) else None
    return items, next_cursor, has_more
