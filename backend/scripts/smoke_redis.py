"""Real Redis smoke test for Phase 5 Lua scripts, generation invalidation, TTLs, and advisory locks.

Prerequisites:
  1. Install optional Redis client: pip install redis>=5.0.0
  2. Start a real Redis server and set REDIS_URL (default: redis://127.0.0.1:6379/15)
  3. Run: backend\\.venv\\Scripts\\python.exe backend\\scripts\\smoke_redis.py
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.infra.redis_client import RedisTaskLock, TaskCache, create_redis_client, ping_redis


def main() -> int:
    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/15").strip()
    client = create_redis_client(redis_url=redis_url)
    if client is None:
        print("[ERROR] Optional 'redis' package is missing or REDIS_URL is invalid.")
        return 1

    status, details = ping_redis(client)
    if status != "ok":
        print(f"[ERROR] Redis unreachable at {redis_url}: {details}")
        return 1

    uid = f"smoke-user-{uuid.uuid4().hex[:8]}"
    tid = f"smoke-task-{uuid.uuid4().hex[:8]}"
    cache = TaskCache(client=client, active_ttl_seconds=15, terminal_ttl_seconds=300)
    lock = RedisTaskLock(client=client)

    try:
        # 1. Miss -> populate -> hit
        hit, gen0 = cache.get_with_generation(uid, tid)
        assert hit is None and gen0 == "0", f"Unexpected miss: {(hit, gen0)}"
        doc_v1 = {"task_id": tid, "user_id": uid, "status": "queued", "task_version": 1, "updated_at": "2026-12-30T10:00:00+00:00"}
        assert cache.set_if_generation_matches(uid, tid, doc_v1, gen0) is True
        hit, _ = cache.get_with_generation(uid, tid)
        assert hit and hit["status"] == "queued"

        # 2. Retryable terminal ('failed') uses short active TTL (15s), NOT 300s
        assert cache.invalidate(uid, tid) is True
        _, gen1 = cache.get_with_generation(uid, tid)
        assert gen1 == "1"
        doc_failed = {**doc_v1, "status": "failed", "task_version": 2}
        assert cache.set_if_generation_matches(uid, tid, doc_failed, gen1) is True
        ttl_failed = client.ttl(f"af:v1:task:{uid}:{tid}")
        assert 1 <= ttl_failed <= 15, f"Expected short TTL for failed, got {ttl_failed}"

        # 3. Stale reader under gen0 CANNOT overwrite after invalidation
        assert cache.set_if_generation_matches(uid, tid, doc_v1, gen0) is False

        # 4. Monotonic task_version blocks stale overwrite within same generation
        doc_v1_late = {**doc_v1, "task_version": 1, "updated_at": "2026-12-30T12:00:00+00:00"}
        assert cache.set_if_generation_matches(uid, tid, doc_v1_late, gen1) is False

        # 5. Immutable terminal ('completed') uses long TTL (300s)
        assert cache.invalidate(uid, tid) is True
        _, gen2 = cache.get_with_generation(uid, tid)
        doc_done = {**doc_v1, "status": "completed", "task_version": 3}
        assert cache.set_if_generation_matches(uid, tid, doc_done, gen2) is True
        ttl_done = client.ttl(f"af:v1:task:{uid}:{tid}")
        assert ttl_done > 15, f"Expected long TTL for completed, got {ttl_done}"

        # 6. Token-fenced advisory lock acquire, wrong-token reject, renew, expiry, release
        tok1 = lock.acquire(tid, ttl_seconds=2)
        assert tok1 is not None
        assert lock.acquire(tid, ttl_seconds=2) is None
        assert lock.renew(tid, "wrong-token", ttl_seconds=2) is False
        assert lock.release(tid, "wrong-token") is False
        assert lock.renew(tid, tok1, ttl_seconds=2) is True
        time.sleep(2.2)
        tok2 = lock.acquire(tid, ttl_seconds=5)
        assert tok2 is not None and tok2 != tok1
        assert lock.release(tid, tok1) is False
        assert lock.release(tid, tok2) is True

        print("[OK] All real Redis Lua scripts, generation invalidation, TTLs, and advisory lock checks passed.")
        return 0
    finally:
        client.delete(
            f"af:v1:task:{uid}:{tid}",
            f"af:v1:task_gen:{uid}:{tid}",
            f"af:v1:lock:task:{tid}",
        )
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
