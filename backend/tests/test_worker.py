from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import threading
import time
from typing import Any
import uuid

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
import pytest

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.main import create_app
from app.tasks.fencing import (
    ExecutionGuard,
    FencedCheckpointer,
    LeaseLostError,
    ShutdownRequestedError,
    SingleInstanceLock,
    TaskCancelledError,
    TaskTimeoutError,
    WorkerLockError,
)
from app.tasks.repository import TaskRepository
from app.tasks.retry_policy import classify_failure, compute_backoff_seconds
from app.worker import TaskWorker


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    return datetime.fromisoformat(val)


class InMemoryLeaseQueue:
    """Thread-safe in-memory equivalent of the 4 Postgres RPC functions for deterministic testing."""

    def __init__(self, tasks: dict[str, dict[str, Any]], now_fn=None) -> None:
        self._tasks = tasks
        self._lock = threading.Lock()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.released_calls: list[tuple[str, str, str]] = []
        self.renew_calls: int = 0

    def claim_next(self, worker_id: str, lease_seconds: int) -> dict[str, Any] | None:
        with self._lock:
            now = self._now_fn()
            candidates: list[dict[str, Any]] = []
            for row in self._tasks.values():
                if int(row.get("attempt_count") or 0) >= int(row.get("max_attempts") or 3):
                    continue
                status = row.get("status")
                next_retry = _parse_iso(row.get("next_retry_at"))
                lease_exp = _parse_iso(row.get("lease_expires_at"))
                if status in ("queued", "retrying") and (next_retry is None or next_retry <= now):
                    candidates.append(row)
                elif status == "running" and lease_exp is not None and lease_exp <= now:
                    candidates.append(row)

            if not candidates:
                return None

            candidates.sort(
                key=lambda r: (
                    0 if r.get("status") == "running" else 1,
                    r.get("next_retry_at") or r.get("queued_at") or r.get("created_at") or "",
                )
            )
            chosen = candidates[0]
            chosen["status"] = "running"
            chosen["worker_id"] = worker_id
            chosen["lease_token"] = str(uuid.uuid4())
            chosen["lease_expires_at"] = _iso(now + timedelta(seconds=lease_seconds))
            chosen["heartbeat_at"] = _iso(now)
            chosen["started_at"] = chosen.get("started_at") or _iso(now)
            chosen["attempt_count"] = int(chosen.get("attempt_count") or 0) + 1
            chosen["next_retry_at"] = None
            chosen["updated_at"] = _iso(now)
            return dict(chosen)

    def renew_lease(self, task_id: str, worker_id: str, lease_token: str, lease_seconds: int) -> bool:
        with self._lock:
            self.renew_calls += 1
            row = self._tasks.get(task_id)
            if (
                not row
                or row.get("status") != "running"
                or row.get("worker_id") != worker_id
                or row.get("lease_token") != lease_token
            ):
                return False
            now = self._now_fn()
            row["lease_expires_at"] = _iso(now + timedelta(seconds=lease_seconds))
            row["heartbeat_at"] = _iso(now)
            row["updated_at"] = _iso(now)
            return True

    def release_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        reason: str = "Worker shutting down gracefully",
    ) -> bool:
        with self._lock:
            row = self._tasks.get(task_id)
            if (
                not row
                or row.get("status") != "running"
                or row.get("worker_id") != worker_id
                or row.get("lease_token") != lease_token
            ):
                return False
            now = self._now_fn()
            row["status"] = "queued"
            row["worker_id"] = None
            row["lease_token"] = None
            row["lease_expires_at"] = None
            row["heartbeat_at"] = None
            row["attempt_count"] = max(0, int(row.get("attempt_count") or 0) - 1)
            row["last_error"] = reason
            row["queued_at"] = _iso(now)
            row["updated_at"] = _iso(now)
            self.released_calls.append((task_id, worker_id, lease_token))
            return True

    def recover_expired(self, max_batch: int = 50) -> int:
        with self._lock:
            now = self._now_fn()
            count = 0
            for row in self._tasks.values():
                if count >= max_batch:
                    break
                if int(row.get("attempt_count") or 0) < int(row.get("max_attempts") or 3):
                    continue
                status = row.get("status")
                lease_exp = _parse_iso(row.get("lease_expires_at"))
                if (status == "running" and lease_exp is not None and lease_exp <= now) or status in (
                    "queued",
                    "retrying",
                ):
                    row["status"] = "failed"
                    row["worker_id"] = None
                    row["lease_token"] = None
                    row["lease_expires_at"] = None
                    row["heartbeat_at"] = None
                    row["next_retry_at"] = None
                    row["failure_type"] = row.get("failure_type") or "transient"
                    row["error"] = row.get("error") or "Maximum retry attempts exhausted."
                    row["last_error"] = row.get("last_error") or "Maximum retry attempts exhausted."
                    row["completed_at"] = _iso(now)
                    row["updated_at"] = _iso(now)
                    count += 1
            return count


class FakeRepo:
    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        self.tasks = tasks
        self.drafts: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            row = self.tasks.get(task_id)
            if not row:
                return None
            if user_id and row.get("user_id") != user_id:
                return None
            return dict(row)

    def update(
        self,
        task_id: str,
        updates: dict[str, Any],
        expected_status: str | None = None,
        user_id: str | None = None,
        extra_eq: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self.tasks.get(task_id)
            if not row:
                return None
            if user_id and row.get("user_id") != user_id:
                return None
            if expected_status is not None and row.get("status") != expected_status:
                return None
            if extra_eq and any(row.get(k) != v for k, v in extra_eq.items()):
                return None
            row.update(updates)
            return dict(row)

    def upsert_draft(self, draft: dict[str, Any]) -> None:
        with self._lock:
            self.drafts[draft["draft_id"]] = dict(draft)


class FakeTableDB:
    """Minimal table fake for TaskRunner._build_session_memory_context & retry_task tests."""

    def __init__(self, tasks: dict[str, dict[str, Any]]) -> None:
        self.tasks = tasks

    class _Query:
        def __init__(self, store: dict[str, dict[str, Any]]) -> None:
            self._store = store
            self._op = "select"
            self._payload: dict[str, Any] | None = None
            self._filters: list[tuple[str, Any]] = []

        def select(self, _cols: str):
            self._op = "select"
            return self

        def update(self, payload: dict[str, Any]):
            self._op = "update"
            self._payload = dict(payload)
            return self

        def eq(self, col: str, val: Any):
            self._filters.append((col, val))
            return self

        def in_(self, col: str, vals: list[Any]):
            s = set(vals)
            self._filters.append((col, s))
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, _n: int):
            return self

        def execute(self):
            class _R:
                def __init__(self, data):
                    self.data = data

            if self._op == "update" and self._payload is not None:
                matched = []
                for row in self._store.values():
                    if all(row.get(c) == v for c, v in self._filters):
                        row.update(self._payload)
                        matched.append(dict(row))
                return _R(matched)

            rows = []
            for row in self._store.values():
                ok = True
                for c, v in self._filters:
                    if isinstance(v, set):
                        if row.get(c) not in v:
                            ok = False
                            break
                    elif row.get(c) != v:
                        ok = False
                        break
                if ok:
                    rows.append(dict(row))
            return _R(rows)

    def table(self, _name: str):
        return self._Query(self.tasks)


class ScriptedLLM:
    def __init__(self, responses: list[Any], hook=None) -> None:
        self._responses = responses
        self._idx = 0
        self._hook = hook
        self.calls = 0

    def invoke(self, _messages):
        self.calls += 1
        if self._hook is not None:
            self._hook(self.calls)
        if self._idx >= len(self._responses):
            return AIMessage(content="Done.")
        item = self._responses[self._idx]
        self._idx += 1
        if isinstance(item, Exception):
            raise item
        return item


def _make_task(
    task_id: str = "task_1",
    status: str = "queued",
    attempt_count: int = 0,
    max_attempts: int = 3,
    **extra,
) -> dict[str, Any]:
    now = _iso(datetime.now(timezone.utc))
    doc = {
        "task_id": task_id,
        "session_id": f"sess_{task_id}",
        "user_id": "user-a",
        "prompt": "Say hello cleanly",
        "status": status,
        "plan": [],
        "steps": [],
        "tool_calls": [],
        "pending_draft": None,
        "result": None,
        "error": None,
        "step_count": 0,
        "max_steps": 8,
        "attempt_count": attempt_count,
        "max_attempts": max_attempts,
        "worker_id": None,
        "lease_token": None,
        "lease_expires_at": None,
        "heartbeat_at": None,
        "next_retry_at": None,
        "failure_type": None,
        "last_error": None,
        "queued_at": now,
        "started_at": None,
        "completed_at": None,
        "cancelled_at": None,
        "created_at": now,
        "updated_at": now,
    }
    doc.update(extra)
    return doc


# ---------- 1. Claiming, max_attempts enforcement, and concurrency ----------


def test_claim_enforces_max_attempts_for_queued_retrying_and_expired_running():
    now = datetime.now(timezone.utc)
    expired = _iso(now - timedelta(seconds=30))
    tasks = {
        "t_queued_exhausted": _make_task("t_queued_exhausted", status="queued", attempt_count=3, max_attempts=3),
        "t_retrying_exhausted": _make_task("t_retrying_exhausted", status="retrying", attempt_count=3, max_attempts=3),
        "t_running_exhausted": _make_task(
            "t_running_exhausted",
            status="running",
            attempt_count=3,
            max_attempts=3,
            lease_expires_at=expired,
        ),
    }
    q = InMemoryLeaseQueue(tasks)

    assert q.claim_next("w1", 60) is None
    assert q.recover_expired() == 3
    for t in tasks.values():
        assert t["status"] == "failed"
        assert t["completed_at"] is not None


def test_concurrent_claims_yield_single_winner():
    tasks = {"t1": _make_task("t1", status="queued")}
    q = InMemoryLeaseQueue(tasks)
    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = []
    lock = threading.Lock()

    def _attempt(wid: str) -> None:
        barrier.wait()
        claimed = q.claim_next(wid, 60)
        with lock:
            results.append(claimed)

    th1 = threading.Thread(target=_attempt, args=("worker-1",))
    th2 = threading.Thread(target=_attempt, args=("worker-2",))
    th1.start()
    th2.start()
    th1.join()
    th2.join()

    winners = [r for r in results if r is not None]
    losers = [r for r in results if r is None]
    assert len(winners) == 1
    assert len(losers) == 1
    assert winners[0]["attempt_count"] == 1
    assert winners[0]["lease_token"] is not None


def test_manual_retry_grants_fresh_attempt_when_exhausted(monkeypatch):
    tasks = {"t1": _make_task("t1", status="failed", attempt_count=3, max_attempts=3, error="Timeout")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))
    runner = TaskRunner(enable_checkpointer=False)

    outcome, updated = runner.retry_task("t1", user_id="user-a")
    assert outcome == "ok"
    assert updated is not None
    assert updated["status"] == "queued"
    assert updated["attempt_count"] == 3
    assert updated["max_attempts"] == 4

    q = InMemoryLeaseQueue(tasks)
    claimed = q.claim_next("worker-1", 60)
    assert claimed is not None
    assert claimed["attempt_count"] == 4


# ---------- 2. Lease renewal, FencedCheckpointer & stale worker protection ----------


def test_fenced_checkpointer_blocks_sqlite_writes_after_abort():
    guard = ExecutionGuard()
    saver = FencedCheckpointer(InMemorySaver(), guard)

    # Lease loss blocks put / put_writes / delete_thread.
    guard.trigger_lease_lost()
    with pytest.raises(LeaseLostError):
        saver.put({}, {}, {}, {})
    with pytest.raises(LeaseLostError):
        saver.put_writes({}, [], "tid")
    with pytest.raises(LeaseLostError):
        saver.delete_thread("t1")

    g_cancel = ExecutionGuard()
    g_cancel.trigger_cancelled()
    with pytest.raises(TaskCancelledError):
        FencedCheckpointer(InMemorySaver(), g_cancel).put({}, {}, {}, {})

    g_to = ExecutionGuard()
    g_to.trigger_timeout()
    with pytest.raises(TaskTimeoutError):
        FencedCheckpointer(InMemorySaver(), g_to).put({}, {}, {}, {})

    g_sd = ExecutionGuard()
    g_sd.trigger_shutdown()
    with pytest.raises(ShutdownRequestedError):
        FencedCheckpointer(InMemorySaver(), g_sd).put({}, {}, {}, {})


def test_stale_worker_cannot_overwrite_reclaimed_task_or_upsert_draft(monkeypatch):
    tasks = {"t1": _make_task("t1", status="queued", prompt="Draft email to Aarav")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)

    def _steal_lease(_call_no: int) -> None:
        if _call_no == 1:
            # Simulate lease expiration & another worker reclaiming the task mid-execution.
            tasks["t1"]["worker_id"] = "worker-2"
            tasks["t1"]["lease_token"] = "new-token-from-worker-2"
            tasks["t1"]["attempt_count"] = 2

    llm = ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["aarav.demo@example.com"],
                            "subject": "Interview",
                            "body": "Hello Aarav, testing stale worker fencing.",
                        },
                    }
                ],
            ),
        ],
        hook=_steal_lease,
    )
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=runner,
        worker_id="worker-1",
        heartbeat_interval_seconds=10.0,
    )

    outcome = worker.run_once()
    assert outcome == "lease_lost"
    # Worker 2's lease and attempt_count remain completely intact; no stale draft written!
    assert tasks["t1"]["status"] == "running"
    assert tasks["t1"]["worker_id"] == "worker-2"
    assert tasks["t1"]["lease_token"] == "new-token-from-worker-2"
    assert repo.drafts == {}


# ---------- 3. Safe cancellation during execution ----------


def test_cancelled_task_is_never_marked_completed(monkeypatch):
    tasks = {"t1": _make_task("t1", status="queued")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)

    def _cancel_mid_run(_call_no: int) -> None:
        if _call_no == 1:
            tasks["t1"]["status"] = "cancelled"
            tasks["t1"]["worker_id"] = None
            tasks["t1"]["lease_token"] = None

    llm = ScriptedLLM(
        [AIMessage(content="1. Reply"), AIMessage(content="Should never be saved.")],
        hook=_cancel_mid_run,
    )
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=runner,
        worker_id="worker-1",
        heartbeat_interval_seconds=10.0,
    )

    outcome = worker.run_once()
    assert outcome == "cancelled"
    assert tasks["t1"]["status"] == "cancelled"
    assert tasks["t1"]["result"] is None


# ---------- 4. Crash recovery from existing SQLite checkpoint ----------


def test_worker_recovers_checkpoint_without_rerunning_llm(tmp_path: Path, monkeypatch):
    ckpt_file = tmp_path / "checkpoints.sqlite"
    tasks = {"t_crash": _make_task("t_crash", status="queued", prompt="Draft email to Aarav")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))

    # Simulate Worker 1 writing the paused approval checkpoint to SQLite and crashing BEFORE updating Postgres.
    llm1 = ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_r",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["aarav.demo@example.com"],
                            "subject": "Recovered Draft",
                            "body": "Hello Aarav, verifying crash recovery from SQLite checkpoint.",
                        },
                    }
                ],
            ),
        ]
    )
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=ckpt_file)
    paused_doc = runner1.execute_claimed_task(tasks["t_crash"], guard=ExecutionGuard())
    assert paused_doc["status"] == "awaiting_approval"
    runner1.close()

    # Worker 2 restarts from the same SQLite file; Postgres still shows 'queued'.
    llm2 = ScriptedLLM([AIMessage(content="SHOULD NOT BE CALLED")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=ckpt_file)
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    worker2 = TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="worker-2")

    outcome = worker2.run_once()
    runner2.close()

    assert outcome == "awaiting_approval"
    assert llm2.calls == 0  # Zero wasted LLM calls!
    assert tasks["t_crash"]["status"] == "awaiting_approval"
    assert tasks["t_crash"]["pending_draft"]["subject"] == "Recovered Draft"
    assert len(repo.drafts) == 1


# ---------- 5. Timeout handling (cooperative + uninterruptible safety invariant) ----------


def test_cooperative_timeout_schedules_retry_with_backoff():
    tasks = {"t_to": _make_task("t_to", status="queued", attempt_count=0, max_attempts=3)}
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)

    class CooperativeSlowRunner:
        def execute_claimed_task(self, _task_doc, guard: ExecutionGuard | None = None):
            assert guard is not None
            while not guard.is_aborted:
                time.sleep(0.01)
            guard.check()

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=CooperativeSlowRunner(),  # type: ignore[arg-type]
        worker_id="worker-1",
        task_timeout_seconds=0.1,
        drain_seconds=1.0,
        heartbeat_interval_seconds=10.0,
        retry_base_seconds=5.0,
    )

    outcome = worker.run_once()
    assert outcome == "retrying"
    assert tasks["t_to"]["status"] == "retrying"
    assert tasks["t_to"]["failure_type"] == "timeout"
    assert tasks["t_to"]["next_retry_at"] is not None
    assert tasks["t_to"]["lease_token"] is None
    assert tasks["t_to"]["worker_id"] is None


def test_uninterruptible_timeout_refuses_to_release_lease_or_start_next_task():
    tasks = {
        "t_stuck": _make_task("t_stuck", status="queued"),
        "t_next": _make_task("t_next", status="queued"),
    }
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    release_gate = threading.Event()

    class UninterruptibleRunner:
        def execute_claimed_task(self, _task_doc, guard: ExecutionGuard | None = None):
            # Simulates a blocked C/network call ignoring cooperative abort.
            release_gate.wait(timeout=2.0)
            return {"status": "completed", "result": "too late"}

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=UninterruptibleRunner(),  # type: ignore[arg-type]
        worker_id="worker-1",
        task_timeout_seconds=0.1,
        drain_seconds=0.15,
        heartbeat_interval_seconds=10.0,
    )

    try:
        outcome = worker.run_once()
        assert outcome == "stuck_exit"
        assert worker.fatal_stuck is True
        # Lease was NOT released and task was NOT returned to queue while thread is alive!
        assert q.released_calls == []
        assert tasks["t_stuck"]["status"] == "running"
        assert tasks["t_stuck"]["lease_token"] is not None

        # Subsequent run_once() refuses to claim t_next.
        assert worker.run_once() == "idle"
        assert tasks["t_next"]["status"] == "queued"
    finally:
        release_gate.set()


# ---------- 6. Graceful shutdown without consuming retry attempts ----------


def test_graceful_shutdown_releases_lease_without_consuming_attempt():
    tasks = {"t_sd": _make_task("t_sd", status="queued", attempt_count=0, max_attempts=3)}
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    shutdown_event = threading.Event()

    class CooperativeRunner:
        def execute_claimed_task(self, _task_doc, guard: ExecutionGuard | None = None):
            assert guard is not None
            shutdown_event.set()
            while not guard.is_aborted:
                time.sleep(0.01)
            guard.check()

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=CooperativeRunner(),  # type: ignore[arg-type]
        worker_id="worker-1",
        shutdown_event=shutdown_event,
        shutdown_grace_seconds=0.1,
        drain_seconds=1.0,
        heartbeat_interval_seconds=10.0,
    )

    outcome = worker.run_once()
    assert outcome == "released"
    assert len(q.released_calls) == 1
    assert tasks["t_sd"]["status"] == "queued"
    assert tasks["t_sd"]["attempt_count"] == 0  # Retry budget preserved!
    assert tasks["t_sd"]["lease_token"] is None
    assert tasks["t_sd"]["worker_id"] is None


# ---------- 7. Failure classification, backoff, lock & API isolation ----------


def test_failure_classification_and_backoff_math():
    assert classify_failure(exc=TimeoutError("timed out")) == "timeout"
    assert classify_failure(error_text="Ollama is unreachable at http://127.0.0.1:11434.") == "transient"
    assert classify_failure(error_text="Ollama model 'qwen2.5:3b' is not installed.") == "permanent"
    assert classify_failure(error_text="No valid recipient email address available.") == "permanent"

    rng = random.Random(42)
    assert compute_backoff_seconds(1, base_seconds=5.0, max_seconds=60.0, jitter_ratio=0.0) == 5.0
    assert compute_backoff_seconds(2, base_seconds=5.0, max_seconds=60.0, jitter_ratio=0.0) == 10.0
    assert compute_backoff_seconds(10, base_seconds=5.0, max_seconds=60.0, jitter_ratio=0.0) == 60.0
    jittered = compute_backoff_seconds(2, base_seconds=5.0, max_seconds=60.0, jitter_ratio=0.2, rng=rng)
    assert 10.0 <= jittered <= 12.0


def test_single_instance_lock_blocks_second_holder(tmp_path: Path):
    lock_file = tmp_path / "checkpoints.sqlite.lock"
    lock1 = SingleInstanceLock(lock_file)
    lock2 = SingleInstanceLock(lock_file)
    lock1.acquire()
    try:
        with pytest.raises(WorkerLockError):
            lock2.acquire()
    finally:
        lock1.release()
    # After release, second holder succeeds.
    lock2.acquire()
    lock2.release()


def test_heartbeat_detects_lease_loss_and_aborts_guard():
    tasks = {"t_hb": _make_task("t_hb", status="queued")}
    q = InMemoryLeaseQueue(tasks)
    repo = FakeRepo(tasks)
    aborted_reason: list[str | None] = []

    class HeartbeatAwareRunner:
        def execute_claimed_task(self, _task_doc, guard: ExecutionGuard | None = None):
            assert guard is not None
            # Wait for first heartbeat tick after another worker steals the lease.
            tasks["t_hb"]["worker_id"] = "worker-other"
            tasks["t_hb"]["lease_token"] = "stolen-token"
            deadline = time.monotonic() + 2.0
            while not guard.is_aborted and time.monotonic() < deadline:
                time.sleep(0.01)
            aborted_reason.append(guard.reason)
            guard.check()

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=HeartbeatAwareRunner(),  # type: ignore[arg-type]
        worker_id="worker-1",
        heartbeat_interval_seconds=0.05,
        task_timeout_seconds=2.0,
        drain_seconds=1.0,
    )

    outcome = worker.run_once()
    assert outcome == "lease_lost"
    assert q.renew_calls >= 1
    assert aborted_reason == ["lease_lost"]


def test_api_process_does_not_open_sqlite_checkpointer(tmp_path: Path, monkeypatch):
    missing_sqlite = tmp_path / "must_not_be_created.sqlite"
    tasks = {
        "task_x": _make_task(
            "task_x",
            status="awaiting_approval",
            user_id="u1",
            pending_draft={
                "draft_id": "d_x",
                "task_id": "task_x",
                "recipients": ["a@example.com"],
                "subject": "Hi",
                "body": "Hello there, testing API SQLite isolation.",
                "status": "pending_approval",
                "note": None,
                "created_at": _iso(datetime.now(timezone.utc)),
                "updated_at": _iso(datetime.now(timezone.utc)),
            },
        )
    }

    class _IsoDB(FakeTableDB):
        class _Q(FakeTableDB._Query):
            def is_(self, col: str, val: Any):
                self._filters.append((col, None if val == "null" else val))
                return self

        def table(self, _name: str):
            return self._Q(self.tasks)

    monkeypatch.setattr(runner_mod, "get_db", lambda: _IsoDB(tasks))
    runner = TaskRunner(checkpoint_db_path=missing_sqlite, enable_checkpointer=False)
    assert runner.checkpointer is None
    assert runner.graph is None
    assert not missing_sqlite.exists()

    app = create_app(runner_override=runner)
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="u1", email="u1@example.com")
    client = TestClient(app)

    # Phase 3: API accepts approve/reject asynchronously WITHOUT ever creating/opening SQLite!
    r_app = client.post("/tasks/task_x/approve", json={"note": "ship it"})
    assert r_app.status_code == 202
    assert r_app.json()["status"] == "queued"
    assert r_app.json()["pending_decision"] == "approved"
    assert not missing_sqlite.exists()


def test_draft_upsert_failure_keeps_awaiting_approval_consistent(monkeypatch):
    tasks = {"t_draft_err": _make_task("t_draft_err", status="queued", prompt="Draft email to Aarav")}
    monkeypatch.setattr(runner_mod, "get_db", lambda: FakeTableDB(tasks))
    q = InMemoryLeaseQueue(tasks)

    class FailingDraftRepo(FakeRepo):
        def upsert_draft(self, _draft: dict[str, Any]) -> None:
            raise RuntimeError("transient postgrest 503")

    repo = FailingDraftRepo(tasks)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_d",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["aarav.demo@example.com"],
                            "subject": "Draft Consistency",
                            "body": "Hello Aarav, testing draft upsert failure handling.",
                        },
                    }
                ],
            ),
        ]
    )
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    worker = TaskWorker(queue=q, repository=repo, runner=runner, worker_id="worker-1")

    outcome = worker.run_once()
    assert outcome == "awaiting_approval"
    assert tasks["t_draft_err"]["status"] == "awaiting_approval"
    assert tasks["t_draft_err"]["pending_draft"]["subject"] == "Draft Consistency"
    assert tasks["t_draft_err"]["lease_token"] is None


def test_migration_sql_avoids_invalid_pg_catalog_special_expressions():
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    sql_files = sorted(migrations_dir.glob("*.sql"))
    assert sql_files

    forbidden = (
        "pg_catalog.greatest(",
        "pg_catalog.least(",
        "pg_catalog.coalesce(",
        "pg_catalog.nullif(",
        "pg_catalog.left(",
    )
    for path in sql_files:
        text = path.read_text(encoding="utf-8").lower()
        for bad in forbidden:
            assert bad not in text, f"Invalid/unsafe expression {bad!r} found in {path.name}"

    rpc_sql = (migrations_dir / "002_worker_claim_rpc.up.sql").read_text(encoding="utf-8")
    rpc_code = "\n".join(
        line for line in rpc_sql.splitlines() if not line.lstrip().startswith("--")
    )
    assert rpc_code.count("SECURITY DEFINER") == 4
    assert rpc_code.count("SET search_path = public, pg_temp") == 4
    assert "REVOKE ALL ON FUNCTION public.claim_next_task" in rpc_code
    assert "GRANT EXECUTE ON FUNCTION public.claim_next_task(text, integer) TO service_role;" in rpc_code


def test_main_uses_os_exit_when_worker_is_fatal_stuck(monkeypatch):
    import app.worker as worker_mod

    closed = {"runner": False, "client": False, "lock": False, "os_exit": None}

    class DummyLock:
        def __init__(self, _path):
            pass

        def acquire(self):
            pass

        def release(self):
            closed["lock"] = True

    class DummyRunner:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            closed["runner"] = True

    class StuckWorker:
        def __init__(self, **_kwargs):
            self.fatal_stuck = False

        def request_shutdown(self):
            pass

        def run_forever(self):
            self.fatal_stuck = True
            return 1

    class SentinelExit(BaseException):
        pass

    def fake_os_exit(code: int):
        closed["os_exit"] = code
        raise SentinelExit(code)

    monkeypatch.setattr(worker_mod, "SingleInstanceLock", DummyLock)
    monkeypatch.setattr(worker_mod, "TaskRunner", DummyRunner)
    monkeypatch.setattr(worker_mod, "TaskWorker", StuckWorker)
    monkeypatch.setattr(worker_mod, "verify_worker_schema_ready", lambda _r: None)
    monkeypatch.setattr(worker_mod, "close_client", lambda: closed.__setitem__("client", True))
    monkeypatch.setattr(worker_mod.os, "_exit", fake_os_exit)

    with pytest.raises(SentinelExit):
        worker_mod.main()

    assert closed["os_exit"] == 1
    assert closed["runner"] is False  # Must NOT close SQLite underneath stuck daemon thread!
    assert closed["client"] is False
    assert closed["lock"] is False  # OS releases lock upon process exit.


def test_main_registers_sigbreak_handler_on_windows(monkeypatch):
    import signal as signal_mod
    import app.worker as worker_mod

    registered: dict[int, object] = {}
    orig_signal = worker_mod.signal.signal

    class DummyLock:
        def __init__(self, _path):
            pass

        def acquire(self):
            pass

        def release(self):
            pass

    class DummyRunner:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            pass

    class CleanWorker:
        def __init__(self, **_kwargs):
            self.fatal_stuck = False

        def request_shutdown(self):
            pass

        def run_forever(self):
            return 0

    def capture_signal(sig, handler):
        registered[sig] = handler
        return orig_signal(sig, handler)

    monkeypatch.setattr(worker_mod, "SingleInstanceLock", DummyLock)
    monkeypatch.setattr(worker_mod, "TaskRunner", DummyRunner)
    monkeypatch.setattr(worker_mod, "TaskWorker", CleanWorker)
    monkeypatch.setattr(worker_mod, "verify_worker_schema_ready", lambda _r: None)
    monkeypatch.setattr(worker_mod, "close_client", lambda: None)
    monkeypatch.setattr(worker_mod.signal, "signal", capture_signal)

    try:
        assert worker_mod.main() == 0
        assert signal_mod.SIGINT in registered
        if hasattr(signal_mod, "SIGTERM"):
            assert signal_mod.SIGTERM in registered
        if hasattr(signal_mod, "SIGBREAK"):
            assert signal_mod.SIGBREAK in registered
            assert registered[signal_mod.SIGBREAK] is registered[signal_mod.SIGINT]
    finally:
        for sig in list(registered):
            orig_signal(sig, signal_mod.SIG_DFL)

