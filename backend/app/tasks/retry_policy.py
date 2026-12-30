from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
from typing import Literal

import httpx

FailureType = Literal["transient", "timeout", "permanent"]

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "deadline exceeded",
)

_TRANSIENT_MARKERS = (
    "unreachable",
    "connection refused",
    "connecterror",
    "failed to connect",
    "service unavailable",
    "503",
    "502",
    "504",
    "500",
    "rate limit",
    "429",
    "temporarily unavailable",
    "network",
    "connection reset",
    "databaseerror",
    "apierror",
)

_PERMANENT_MARKERS = (
    "not installed",
    "ollama pull",
    "does not support tools",
    "max steps limit",
    "no valid recipient email",
    "invalid request",
    "invalid arguments",
    "validationerror",
    "not configured",
    "valueerror",
    "checkpoint is missing",
    "cannot resume without restarting",
)


def classify_failure(
    error_text: str | None = None,
    exc: Exception | None = None,
) -> FailureType:
    """Classify a task failure as transient, timeout, or permanent."""
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, (ConnectionError, httpx.ConnectError, httpx.RemoteProtocolError)):
        return "transient"
    if isinstance(exc, ValueError):
        return "permanent"

    text = (error_text or (str(exc) if exc else "")).lower()
    if any(m in text for m in _TIMEOUT_MARKERS):
        return "timeout"
    if any(m in text for m in _PERMANENT_MARKERS):
        return "permanent"
    if any(m in text for m in _TRANSIENT_MARKERS):
        return "transient"
    return "permanent"


def compute_backoff_seconds(
    attempt: int,
    base_seconds: float = 5.0,
    max_seconds: float = 300.0,
    jitter_ratio: float = 0.2,
    rng: random.Random | None = None,
) -> float:
    """Bounded exponential backoff with bounded positive jitter."""
    exp = max(0, int(attempt) - 1)
    raw = min(base_seconds * (2 ** exp), max_seconds)
    if jitter_ratio <= 0:
        return round(raw, 3)
    generator = rng or random
    jitter = generator.uniform(0.0, raw * jitter_ratio)
    return round(min(raw + jitter, max_seconds), 3)


def compute_next_retry_at(
    attempt: int,
    base_seconds: float = 5.0,
    max_seconds: float = 300.0,
    jitter_ratio: float = 0.2,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> str:
    base_now = now or datetime.now(timezone.utc)
    delay = compute_backoff_seconds(
        attempt=attempt,
        base_seconds=base_seconds,
        max_seconds=max_seconds,
        jitter_ratio=jitter_ratio,
        rng=rng,
    )
    return (base_now + timedelta(seconds=delay)).isoformat()
