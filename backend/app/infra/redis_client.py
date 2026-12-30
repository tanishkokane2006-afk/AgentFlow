from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable
import uuid

from app.config import settings

# Only truly immutable terminal states receive the long terminal TTL.
# 'failed' and 'cancelled' can be manually retried via POST /tasks/{id}/retry, so they
# use the shorter active TTL to bound worst-case staleness if Redis blips during invalidation.
IMMUTABLE_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "rejected"})

logger = logging.getLogger("agentflow.redis")

# Atomic Lua script: fill cache ONLY if generation counter still matches AND incoming
# monotonic version (with updated_at tie-breaker) is not older than existing cached data.
SET_IF_GEN_MATCHES_LUA = """
local cur_gen = redis.call('GET', KEYS[2]) or '0'
if cur_gen ~= ARGV[3] then
    return 0
end
local existing_raw = redis.call('GET', KEYS[1])
if existing_raw then
    local ok, existing = pcall(cjson.decode, existing_raw)
    if ok and type(existing) == 'table' then
        local cur_ver = tonumber(existing.version) or 0
        local new_ver = tonumber(ARGV[4]) or 0
        if new_ver < cur_ver then
            return 0
        end
        if new_ver == cur_ver then
            local cur_ts = tostring(existing.updated_at or '')
            local new_ts = tostring(ARGV[5] or '')
            if cur_ts ~= '' and new_ts < cur_ts then
                return 0
            end
        end
    end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""

# Atomic Lua script: bump generation counter and delete cached payload in one step.
INVALIDATE_WITH_GEN_LUA = """
local gen = redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[1]))
redis.call('DEL', KEYS[1])
return gen
"""

# Atomic Lua script: renew advisory lock ONLY if caller still owns the exact token.
RENEW_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""

# Atomic Lua script: release advisory lock ONLY if caller still owns the exact token.
RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""


def _extract_monotonic_version(doc: dict[str, Any]) -> int:
    """Return the DB-maintained monotonic task_version counter (migration 005).

    If task_version is absent (pre-migration legacy row), returns 0 so the Lua script
    falls back cleanly to the updated_at timestamp tie-breaker rather than using a
    fragile composite formula.
    """
    raw = doc.get("task_version")
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


class RedisCircuitBreaker:
    """Thread-safe circuit breaker so Redis outages never add per-request timeout latency."""

    def __init__(
        self,
        threshold: int = 3,
        cooldown_seconds: float = 15.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_seconds = max(0.5, float(cooldown_seconds))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._open_until: float = 0.0

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def allow_request(self) -> bool:
        with self._lock:
            return self._clock() >= self._open_until

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._open_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.threshold:
                self._open_until = self._clock() + self.cooldown_seconds


def create_redis_client(
    redis_url: str | None = None,
    connect_timeout: float | None = None,
    socket_timeout: float | None = None,
) -> Any | None:
    """Lazily import optional `redis` package and return a client, or None if disabled/missing."""
    if not settings.redis_enabled and not redis_url:
        return None
    url = (redis_url if redis_url is not None else settings.redis_url).strip()
    if not url:
        return None
    try:
        import redis  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("REDIS_ENABLED is true, but optional package 'redis' is not installed; degrading to PostgreSQL only.")
        return None

    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=(
            settings.redis_connect_timeout_seconds if connect_timeout is None else connect_timeout
        ),
        socket_timeout=(
            settings.redis_socket_timeout_seconds if socket_timeout is None else socket_timeout
        ),
        retry_on_timeout=False,
    )


def _task_key(user_id: str, task_id: str) -> str:
    return f"af:v1:task:{user_id}:{task_id}"


def _gen_key(user_id: str, task_id: str) -> str:
    return f"af:v1:task_gen:{user_id}:{task_id}"


def _lock_key(task_id: str) -> str:
    return f"af:v1:lock:task:{task_id}"


class TaskCache:
    """Optional owner-scoped task cache using generation counters + monotonic DB version checks.

    PostgreSQL remains strictly authoritative; every error fails open.
    """

    def __init__(
        self,
        client: Any | None = None,
        breaker: RedisCircuitBreaker | None = None,
        active_ttl_seconds: int | None = None,
        terminal_ttl_seconds: int | None = None,
    ) -> None:
        self._client = client
        self.breaker = breaker or RedisCircuitBreaker(
            threshold=settings.redis_circuit_breaker_threshold,
            cooldown_seconds=settings.redis_circuit_breaker_cooldown_seconds,
        )
        self.active_ttl_seconds = (
            settings.redis_cache_ttl_active_seconds
            if active_ttl_seconds is None
            else max(1, int(active_ttl_seconds))
        )
        self.terminal_ttl_seconds = (
            settings.redis_cache_ttl_terminal_seconds
            if terminal_ttl_seconds is None
            else max(1, int(terminal_ttl_seconds))
        )
        self.gen_ttl_seconds = max(self.terminal_ttl_seconds * 2, 600)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def _ttl_for(self, doc: dict[str, Any]) -> int:
        status = str(doc.get("status") or "")
        return (
            self.terminal_ttl_seconds
            if status in IMMUTABLE_TERMINAL_STATUSES
            else self.active_ttl_seconds
        )

    def get_with_generation(self, user_id: str | None, task_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return (cached_task_or_none, generation_token_or_none).

        Skips caching for legacy rows with user_id=None to prevent cross-user exposure.
        """
        if not self._client or not user_id or not self.breaker.allow_request():
            return None, None
        try:
            gen_raw = self._client.get(_gen_key(user_id, task_id))
            gen = str(gen_raw) if gen_raw is not None else "0"
            raw = self._client.get(_task_key(user_id, task_id))
            self.breaker.record_success()
            if not raw:
                return None, gen
            envelope = json.loads(raw)
            if isinstance(envelope, dict) and isinstance(envelope.get("data"), dict):
                return envelope["data"], gen
            return None, gen
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning("Redis cache get failed (%s); falling back to PostgreSQL.", type(exc).__name__)
            return None, None

    def set_if_generation_matches(
        self,
        user_id: str | None,
        task_id: str,
        doc: dict[str, Any],
        expected_gen: str | None,
    ) -> bool:
        """Populate cache ONLY if generation counter is unchanged and DB version is not older."""
        if not self._client or not user_id or expected_gen is None or not self.breaker.allow_request():
            return False
        version = _extract_monotonic_version(doc)
        updated_at = str(doc.get("updated_at") or "")
        envelope = json.dumps({"data": doc, "version": version, "updated_at": updated_at}, default=str)
        ttl = self._ttl_for(doc)
        try:
            written = self._client.eval(
                SET_IF_GEN_MATCHES_LUA,
                2,
                _task_key(user_id, task_id),
                _gen_key(user_id, task_id),
                envelope,
                str(ttl),
                str(expected_gen),
                str(version),
                updated_at,
            )
            self.breaker.record_success()
            return bool(written)
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning("Redis cache set failed (%s); continuing without cache.", type(exc).__name__)
            return False

    def invalidate(self, user_id: str | None, task_id: str) -> bool:
        """Atomically bump generation counter and delete cached task payload post-commit."""
        if not self._client or not user_id or not self.breaker.allow_request():
            return False
        try:
            self._client.eval(
                INVALIDATE_WITH_GEN_LUA,
                2,
                _task_key(user_id, task_id),
                _gen_key(user_id, task_id),
                str(self.gen_ttl_seconds),
            )
            self.breaker.record_success()
            return True
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning("Redis cache invalidate failed (%s); TTL bounds staleness.", type(exc).__name__)
            return False


class RedisTaskLock:
    """Strictly advisory, token-fenced Redis distributed lock.

    Authoritative ownership ALWAYS remains PostgreSQL lease_token fencing +
    OS-level SQLite SingleInstanceLock.
    """

    def __init__(
        self,
        client: Any | None = None,
        breaker: RedisCircuitBreaker | None = None,
    ) -> None:
        self._client = client
        self.breaker = breaker or RedisCircuitBreaker(
            threshold=settings.redis_circuit_breaker_threshold,
            cooldown_seconds=settings.redis_circuit_breaker_cooldown_seconds,
        )

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def acquire(self, task_id: str, ttl_seconds: int) -> str | None:
        if not self._client or not self.breaker.allow_request():
            return None
        token = str(uuid.uuid4())
        ttl_ms = max(1000, int(ttl_seconds) * 1000)
        try:
            ok = self._client.set(_lock_key(task_id), token, nx=True, px=ttl_ms)
            self.breaker.record_success()
            return token if ok else None
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning(
                "Advisory Redis lock acquire failed for %s (%s); proceeding with authoritative PG lease.",
                task_id,
                type(exc).__name__,
            )
            return None

    def renew(self, task_id: str, token: str | None, ttl_seconds: int) -> bool:
        if not self._client or not token or not self.breaker.allow_request():
            return False
        ttl_ms = max(1000, int(ttl_seconds) * 1000)
        try:
            ok = self._client.eval(RENEW_LOCK_LUA, 1, _lock_key(task_id), token, str(ttl_ms))
            self.breaker.record_success()
            return bool(ok)
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning(
                "Advisory Redis lock renew failed for %s (%s); PG lease remains authoritative.",
                task_id,
                type(exc).__name__,
            )
            return False

    def release(self, task_id: str, token: str | None) -> bool:
        if not self._client or not token or not self.breaker.allow_request():
            return False
        try:
            ok = self._client.eval(RELEASE_LOCK_LUA, 1, _lock_key(task_id), token)
            self.breaker.record_success()
            return bool(ok)
        except Exception as exc:
            self.breaker.record_failure()
            logger.warning(
                "Advisory Redis lock release failed for %s (%s); lock expires via TTL.",
                task_id,
                type(exc).__name__,
            )
            return False


def ping_redis(client: Any | None = None) -> tuple[str, dict[str, Any]]:
    """Return ('disabled'|'ok'|'error', details) without marking the app unhealthy."""
    if not settings.redis_enabled and client is None:
        return "disabled", {"enabled": False}
    if client is None:
        return "error", {"enabled": True, "error": "Redis client unavailable (missing url or package)."}
    try:
        client.ping()
        return "ok", {"enabled": True}
    except Exception as exc:
        return "error", {"enabled": True, "error": type(exc).__name__}
