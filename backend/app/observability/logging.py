from __future__ import annotations

from contextlib import contextmanager
import contextvars
from datetime import datetime, timezone
import json
import logging
import sys
from typing import Any, Iterator

_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
_task_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("task_id", default=None)
_worker_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("worker_id", default=None)

_REDACT_KEYS = frozenset({"authorization", "password", "secret", "token", "access_token", "refresh_token", "apikey"})


def get_request_id() -> str | None:
    return _request_id_var.get()


def get_task_id() -> str | None:
    return _task_id_var.get()


def get_worker_id() -> str | None:
    return _worker_id_var.get()


@contextmanager
def bind_log_context(
    *,
    request_id: str | None = None,
    task_id: str | None = None,
    worker_id: str | None = None,
) -> Iterator[None]:
    tokens = []
    if request_id is not None:
        tokens.append((_request_id_var, _request_id_var.set(request_id)))
    if task_id is not None:
        tokens.append((_task_id_var, _task_id_var.set(task_id)))
    if worker_id is not None:
        tokens.append((_worker_id_var, _worker_id_var.set(worker_id)))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


def _sanitize_extra(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k.lower() in _REDACT_KEYS:
            out[k] = "[REDACTED]"
        else:
            out[k] = v
    return out


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON formatter with automatic correlation IDs."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        req_id = _request_id_var.get()
        task_id = _task_id_var.get()
        worker_id = _worker_id_var.get()
        if req_id:
            payload["request_id"] = req_id
        if task_id:
            payload["task_id"] = task_id
        if worker_id:
            payload["worker_id"] = worker_id
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload.update(_sanitize_extra(extra_fields))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(log_level: str = "INFO", log_format: str = "text") -> None:
    """Configure root logger cleanly without duplicating handlers."""
    level = getattr(logging, (log_level or "INFO").upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    fmt_mode = (log_format or "text").strip().lower()
    formatter: logging.Formatter
    if fmt_mode == "json":
        formatter = JsonLogFormatter()
    else:
        formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            handler.setFormatter(formatter)

    # Suppress verbose per-poll HTTP client INFO logs unless DEBUG is explicitly enabled.
    http_level = logging.DEBUG if level <= logging.DEBUG else logging.WARNING
    logging.getLogger("httpx").setLevel(http_level)
    logging.getLogger("httpcore").setLevel(http_level)
