from __future__ import annotations

from datetime import datetime, timezone
import json
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
import pytest

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.infra.redis_client import (
    INVALIDATE_WITH_GEN_LUA,
    RELEASE_LOCK_LUA,
    RENEW_LOCK_LUA,
    SET_IF_GEN_MATCHES_LUA,
    RedisCircuitBreaker,
    RedisTaskLock,
    TaskCache,
    create_redis_client,
    ping_redis,
)
import app.main as main_mod
from app.main import create_app
from app.worker import TaskWorker
from tests.test_worker import FakeRepo, InMemoryLeaseQueue, ScriptedLLM


class FakeRedis:
    """Thread-safe in-memory Redis fake implementing the exact Phase 5 Lua scripts and TTLs."""

    def __init__(self, fail_with: Exception | None = None, clock=None) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._data: dict[str, tuple[str, float | None]] = {}
        self.fail_with = fail_with
        self.set_ttls: dict[str, int] = {}
        self.calls: int = 0

    def _check_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    def _get_raw(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        val, exp = entry
        if exp is not None and self._clock() >= exp:
            del self._data[key]
            return None
        return val

    def ping(self) -> bool:
        self.calls += 1
        self._check_fail()
        return True

    def get(self, key: str) -> str | None:
        self.calls += 1
        self._check_fail()
        with self._lock:
            return self._get_raw(key)

    def set(self, key: str, value: str, nx: bool = False, px: int | None = None, ex: int | None = None) -> bool:
        self.calls += 1
        self._check_fail()
        with self._lock:
            if nx and self._get_raw(key) is not None:
                return False
            exp = None
            if px is not None:
                exp = self._clock() + (px / 1000.0)
                self.set_ttls[key] = px
            elif ex is not None:
                exp = self._clock() + float(ex)
                self.set_ttls[key] = ex
            self._data[key] = (value, exp)
            return True

    def eval(self, script: str, numkeys: int, *args) -> Any:
        self.calls += 1
        self._check_fail()
        keys = list(args[:numkeys])
        argv = list(args[numkeys:])
        with self._lock:
            if script == SET_IF_GEN_MATCHES_LUA:
                payload_key, gen_key = keys
                raw_env, ttl_s, expected_gen, new_ver_s, new_ts = argv
                cur_gen = self._get_raw(gen_key) or "0"
                if cur_gen != str(expected_gen):
                    return 0
                existing_raw = self._get_raw(payload_key)
                if existing_raw:
                    existing = json.loads(existing_raw)
                    cur_ver = int(existing.get("version") or 0)
                    new_ver = int(new_ver_s)
                    if new_ver < cur_ver:
                        return 0
                    if new_ver == cur_ver:
                        cur_ts = str(existing.get("updated_at") or "")
                        if cur_ts and str(new_ts) < cur_ts:
                            return 0
                self._data[payload_key] = (raw_env, self._clock() + float(ttl_s))
                self.set_ttls[payload_key] = int(ttl_s)
                return 1

            if script == INVALIDATE_WITH_GEN_LUA:
                payload_key, gen_key = keys
                gen_ttl_s = int(argv[0])
                cur_gen = int(self._get_raw(gen_key) or "0") + 1
                self._data[gen_key] = (str(cur_gen), self._clock() + float(gen_ttl_s))
                self._data.pop(payload_key, None)
                return cur_gen

            if script == RENEW_LOCK_LUA:
                lock_key = keys[0]
                token, ttl_ms = argv[0], int(argv[1])
                if self._get_raw(lock_key) == token:
                    self._data[lock_key] = (token, self._clock() + (ttl_ms / 1000.0))
                    self.set_ttls[lock_key] = ttl_ms
                    return 1
                return 0

            if script == RELEASE_LOCK_LUA:
                lock_key = keys[0]
                token = argv[0]
                if self._get_raw(lock_key) == token:
                    self._data.pop(lock_key, None)
                    return 1
                return 0

            raise AssertionError("Unknown Lua script")


def _sample_task(task_id: str = "t1", user_id: str = "user-a", status: str = "queued", **extra) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "task_id": task_id,
        "session_id": "sess_1",
        "user_id": user_id,
        "prompt": "List open jobs",
        "status": status,
        "plan": [],
        "steps": [],
        "tool_calls": [],
        "pending_draft": None,
        "result": None,
        "error": None,
        "step_count": 0,
        "max_steps": 8,
        "attempt_count": 0,
        "max_attempts": 3,
        "draft_audit_version": 0,
        "task_version": 1,
        "created_at": now,
        "updated_at": now,
    }
    doc.update(extra)
    return doc


# ---------- 1. Cache hit/miss, owner scoping, TTLs ----------


def test_cache_hit_miss_owner_scoping_and_ttls():
    fake = FakeRedis()
    cache = TaskCache(client=fake, active_ttl_seconds=12, terminal_ttl_seconds=240)

    # Miss returns (None, "0").
    hit, gen = cache.get_with_generation("user-a", "t1")
    assert hit is None
    assert gen == "0"

    # Active task uses active TTL.
    active = _sample_task("t1", "user-a", "running")
    assert cache.set_if_generation_matches("user-a", "t1", active, gen) is True
    assert fake.set_ttls["af:v1:task:user-a:t1"] == 12

    # Hit for owner, miss for another user.
    hit_a, _ = cache.get_with_generation("user-a", "t1")
    assert hit_a is not None and hit_a["status"] == "running"
    hit_b, _ = cache.get_with_generation("user-b", "t1")
    assert hit_b is None

    # Legacy user_id=None rows are never cached.
    assert cache.set_if_generation_matches(None, "t_legacy", _sample_task("t_legacy"), "0") is False
    assert cache.get_with_generation(None, "t_legacy") == (None, None)

    # Retryable terminal states ('failed', 'cancelled') use the SHORT active TTL
    # so a Redis blip during manual retry bounds worst-case staleness to active_ttl_seconds.
    assert cache.invalidate("user-a", "t1") is True
    _, gen_f = cache.get_with_generation("user-a", "t1")
    failed = _sample_task("t1", "user-a", "failed", task_version=2)
    assert cache.set_if_generation_matches("user-a", "t1", failed, gen_f) is True
    assert fake.set_ttls["af:v1:task:user-a:t1"] == 12

    cancelled = _sample_task("t1", "user-a", "cancelled", task_version=3)
    assert cache.set_if_generation_matches("user-a", "t1", cancelled, gen_f) is True
    assert fake.set_ttls["af:v1:task:user-a:t1"] == 12

    # Truly immutable terminal states ('completed', 'rejected') use the long terminal TTL.
    assert cache.invalidate("user-a", "t1") is True
    _, gen2 = cache.get_with_generation("user-a", "t1")
    assert gen2 == "2"
    done = _sample_task("t1", "user-a", "completed", task_version=4)
    assert cache.set_if_generation_matches("user-a", "t1", done, gen2) is True
    assert fake.set_ttls["af:v1:task:user-a:t1"] == 240

    rejected = _sample_task("t1", "user-a", "rejected", task_version=5)
    assert cache.set_if_generation_matches("user-a", "t1", rejected, gen2) is True
    assert fake.set_ttls["af:v1:task:user-a:t1"] == 240


# ---------- 2. Generation-based stale fill race & monotonic version ordering ----------


def test_stale_get_cannot_repopulate_cache_after_commit_invalidation():
    fake = FakeRedis()
    cache = TaskCache(client=fake)

    # Reader 1 sees miss with generation 0 and reads stale row from PG.
    stale_doc = _sample_task("t1", "user-a", "queued", draft_audit_version=0, attempt_count=0)
    _, r1_gen = cache.get_with_generation("user-a", "t1")
    assert r1_gen == "0"

    # Writer commits cancellation and invalidates cache -> generation becomes 1!
    assert cache.invalidate("user-a", "t1") is True

    # Reader 1 wakes up and tries to fill stale row under gen=0 -> REJECTED!
    assert cache.set_if_generation_matches("user-a", "t1", stale_doc, r1_gen) is False
    cached, cur_gen = cache.get_with_generation("user-a", "t1")
    assert cached is None
    assert cur_gen == "1"


def test_monotonic_db_version_blocks_older_overwrite_within_same_generation():
    fake = FakeRedis()
    cache = TaskCache(client=fake)
    _, gen = cache.get_with_generation("user-a", "t1")

    newer = _sample_task("t1", "user-a", "queued", task_version=5, updated_at="2026-12-30T10:00:02+00:00")
    older_ver = _sample_task("t1", "user-a", "failed", task_version=4, updated_at="2026-12-30T10:00:59+00:00")
    same_ver_older_ts = _sample_task("t1", "user-a", "running", task_version=5, updated_at="2026-12-30T10:00:01+00:00")

    assert cache.set_if_generation_matches("user-a", "t1", newer, gen) is True
    # Even with a newer timestamp (e.g. clock skew) or changed status, lower task_version is rejected!
    assert cache.set_if_generation_matches("user-a", "t1", older_ver, gen) is False
    # Same numeric task_version with older timestamp is also rejected!
    assert cache.set_if_generation_matches("user-a", "t1", same_ver_older_ts, gen) is False

    hit, _ = cache.get_with_generation("user-a", "t1")
    assert hit is not None and hit["status"] == "queued"
    assert hit["task_version"] == 5


# ---------- 3. Token-fenced advisory locks & expiry ----------


def test_redis_advisory_lock_acquire_renew_release_and_expiry():
    now_box = [100.0]
    fake = FakeRedis(clock=lambda: now_box[0])
    lock = RedisTaskLock(client=fake)

    tok1 = lock.acquire("t1", ttl_seconds=10)
    assert tok1 is not None
    # Contended acquire fails while unexpired.
    assert lock.acquire("t1", ttl_seconds=10) is None

    # Wrong token cannot renew or release.
    assert lock.renew("t1", "wrong-token", ttl_seconds=10) is False
    assert lock.release("t1", "wrong-token") is False

    # Right token renews before expiry.
    now_box[0] = 108.0
    assert lock.renew("t1", tok1, ttl_seconds=10) is True
    now_box[0] = 115.0
    assert lock.acquire("t1", ttl_seconds=10) is None

    # After expiry, another worker acquires a fresh token; stale tok1 cannot release it!
    now_box[0] = 120.0
    tok2 = lock.acquire("t1", ttl_seconds=10)
    assert tok2 is not None and tok2 != tok1
    assert lock.release("t1", tok1) is False
    assert lock.release("t1", tok2) is True


# ---------- 4. Circuit breaker & graceful degradation ----------


def test_circuit_breaker_opens_and_recovers_after_cooldown():
    now_box = [0.0]
    cb = RedisCircuitBreaker(threshold=2, cooldown_seconds=10.0, clock=lambda: now_box[0])
    fake = FakeRedis(fail_with=ConnectionError("redis down"))
    cache = TaskCache(client=fake, breaker=cb)

    # Two failures open the circuit breaker.
    assert cache.get_with_generation("user-a", "t1") == (None, None)
    assert cache.get_with_generation("user-a", "t1") == (None, None)
    assert cb.is_open is True
    calls_when_opened = fake.calls

    # During cooldown, Redis is NOT even called (zero timeout penalty).
    assert cache.get_with_generation("user-a", "t1") == (None, None)
    assert fake.calls == calls_when_opened

    # After cooldown, probe succeeds and closes the circuit.
    now_box[0] = 11.0
    fake.fail_with = None
    assert cache.get_with_generation("user-a", "t1") == (None, "0")
    assert cb.is_open is False


def test_api_serves_from_pg_when_redis_down_and_health_stays_ok(monkeypatch):
    fake_redis = FakeRedis(fail_with=ConnectionError("redis unreachable"))
    cache = TaskCache(client=fake_redis)
    pg_gets = {"count": 0}
    sample = _sample_task("t1", "user-a", "queued")

    class FakeRunner:
        def get_task(self, task_id, user_id=None):
            pg_gets["count"] += 1
            return sample if task_id == "t1" and user_id == "user-a" else None

        def cancel_task(self, task_id, user_id=None):
            return "ok", {**sample, "status": "cancelled"}

    app = create_app(
        runner_override=FakeRunner(),  # type: ignore[arg-type]
        task_cache_override=cache,
        redis_client_override=fake_redis,
    )
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    client = TestClient(app)

    # API GET succeeds directly from PostgreSQL even while Redis raises!
    r1 = client.get("/tasks/t1")
    assert r1.status_code == 200
    assert r1.json()["task_id"] == "t1"
    assert pg_gets["count"] == 1

    # Cancel also succeeds even when Redis invalidation fails.
    assert client.post("/tasks/t1/cancel").status_code == 200

    # /health reports redis='error' WITHOUT downgrading overall status from 'ok'!
    monkeypatch.setattr(main_mod, "ping_supabase", lambda: (True, None))
    monkeypatch.setattr(main_mod, "check_ollama_health", lambda: (True, True, True, {}))
    h = client.get("/health").json()
    assert h["status"] == "ok"
    assert h["database"] == "ok"
    assert h["ollama"] == "ok"
    assert h["redis"] == "error"


def test_api_cache_hit_and_post_commit_invalidation():
    fake_redis = FakeRedis()
    cache = TaskCache(client=fake_redis)
    pg_gets = {"count": 0}
    row = _sample_task("t1", "user-a", "queued")

    class FakeRunner:
        def get_task(self, task_id, user_id=None):
            pg_gets["count"] += 1
            return dict(row) if task_id == "t1" and user_id == "user-a" else None

        def cancel_task(self, task_id, user_id=None):
            row["status"] = "cancelled"
            return "ok", dict(row)

    app = create_app(
        runner_override=FakeRunner(),  # type: ignore[arg-type]
        task_cache_override=cache,
        redis_client_override=fake_redis,
    )
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    client = TestClient(app)

    assert client.get("/tasks/t1").json()["status"] == "queued"
    assert client.get("/tasks/t1").json()["status"] == "queued"
    assert pg_gets["count"] == 1  # Second GET served from Redis cache!

    assert client.post("/tasks/t1/cancel").status_code == 200
    assert client.get("/tasks/t1").json()["status"] == "cancelled"
    assert pg_gets["count"] == 2  # Post-commit invalidation forced fresh PG read!

    # Cache-Control: no-cache bypasses Redis read cleanly.
    row["status"] = "queued"
    assert client.get("/tasks/t1", headers={"Cache-Control": "no-cache"}).json()["status"] == "queued"
    assert pg_gets["count"] == 3


def test_migration_005_task_version_static_check():
    from pathlib import Path

    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    up_sql = (migrations_dir / "005_task_version.up.sql").read_text(encoding="utf-8")
    down_sql = (migrations_dir / "005_task_version.down.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS task_version bigint NOT NULL DEFAULT 1" in up_sql
    assert "NEW.task_version := OLD.task_version + 1;" in up_sql
    assert "BEFORE UPDATE ON public.tasks" in up_sql
    assert "SET search_path = public, pg_temp" in up_sql
    assert "DROP TRIGGER IF EXISTS trg_tasks_bump_version" in down_sql


def test_redis_disabled_defaults_cleanly():
    assert create_redis_client() is None
    status, details = ping_redis(None)
    assert status == "disabled"
    assert details["enabled"] is False


# ---------- 5. Worker coordination: PG lease strictly authoritative ----------


def test_worker_continues_when_redis_lock_unavailable(monkeypatch):
    from tests.test_worker import FakeTableDB

    tasks = {"t1": _sample_task("t1", "user-a", "queued")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    down_redis = FakeRedis(fail_with=ConnectionError("redis down"))
    cb = RedisCircuitBreaker(threshold=3, cooldown_seconds=15.0)
    cache = TaskCache(client=down_redis, breaker=cb)
    lock = RedisTaskLock(client=down_redis, breaker=cb)

    llm = ScriptedLLM([AIMessage(content="1. Answer"), AIMessage(content="Done cleanly.")])
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=runner,
        worker_id="w1",
        task_cache=cache,
        redis_lock=lock,
    )
    assert worker.run_once() == "completed"
    assert tasks["t1"]["status"] == "completed"


def test_pg_lease_loss_aborts_worker_even_when_redis_lock_is_healthy():
    tasks = {"t_auth": _sample_task("t_auth", "user-a", "queued")}
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    healthy_redis = FakeRedis()
    lock = RedisTaskLock(client=healthy_redis)
    aborted: list[str | None] = []

    class HeartbeatRunner:
        def execute_claimed_task(self, _doc, guard=None):
            assert guard is not None
            # Steal PG lease while advisory Redis lock remains 100% healthy!
            tasks["t_auth"]["worker_id"] = "worker-other"
            tasks["t_auth"]["lease_token"] = "other-pg-token"
            deadline = time.monotonic() + 2.0
            while not guard.is_aborted and time.monotonic() < deadline:
                time.sleep(0.01)
            aborted.append(guard.reason)
            guard.check()

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=HeartbeatRunner(),  # type: ignore[arg-type]
        worker_id="w1",
        heartbeat_interval_seconds=0.05,
        task_timeout_seconds=2.0,
        drain_seconds=1.0,
        redis_lock=lock,
    )
    assert worker.run_once() == "lease_lost"
    assert aborted == ["lease_lost"]
