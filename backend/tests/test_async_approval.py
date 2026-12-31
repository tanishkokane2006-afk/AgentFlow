from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.main import create_app
from app.tasks.fencing import ExecutionGuard
from app.worker import TaskWorker
from tests.test_worker import FakeRepo, InMemoryLeaseQueue, ScriptedLLM


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ThreadSafeTableDB:
    """Thread-safe fake Supabase table layer supporting insert/update/select/eq/is_/in_."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    class _Query:
        def __init__(self, store: dict[str, dict[str, Any]], key: str, lock: threading.Lock) -> None:
            self._store = store
            self._key = key
            self._lock = lock
            self._op = "select"
            self._payload: dict[str, Any] | None = None
            self._filters: list[tuple[str, Any]] = []
            self._order_col: str | None = None
            self._order_desc = False
            self._limit_val: int | None = None

        def select(self, _cols: str):
            self._op = "select"
            return self

        def insert(self, doc: dict[str, Any]):
            self._op = "insert"
            self._payload = dict(doc)
            return self

        def update(self, doc: dict[str, Any]):
            self._op = "update"
            self._payload = dict(doc)
            return self

        def upsert(self, doc: dict[str, Any], on_conflict: str | None = None):
            self._op = "upsert"
            self._key = on_conflict or self._key
            self._payload = dict(doc)
            return self

        def eq(self, col: str, val: Any):
            self._filters.append((col, ("eq", val)))
            return self

        def is_(self, col: str, val: Any):
            target = None if val == "null" else val
            self._filters.append((col, ("is", target)))
            return self

        def in_(self, col: str, vals: list[Any]):
            self._filters.append((col, ("in", set(vals))))
            return self

        def order(self, col: str, desc: bool = False):
            self._order_col = col
            self._order_desc = desc
            return self

        def limit(self, n: int):
            self._limit_val = n
            return self

        def _matches(self, row: dict[str, Any]) -> bool:
            for col, (kind, val) in self._filters:
                if kind == "eq" and row.get(col) != val:
                    return False
                if kind == "is" and row.get(col) is not val:
                    return False
                if kind == "in" and row.get(col) not in val:
                    return False
            return True

        def execute(self):
            class _Resp:
                def __init__(self, data):
                    self.data = data

            with self._lock:
                if self._op == "insert" and self._payload is not None:
                    self._store[self._payload[self._key]] = dict(self._payload)
                    return _Resp([dict(self._payload)])
                if self._op == "upsert" and self._payload is not None:
                    k = self._payload[self._key]
                    if k in self._store:
                        self._store[k].update(self._payload)
                    else:
                        self._store[k] = dict(self._payload)
                    return _Resp([dict(self._store[k])])
                if self._op == "update" and self._payload is not None:
                    matched = []
                    for row in self._store.values():
                        if self._matches(row):
                            row.update(self._payload)
                            matched.append(dict(row))
                    return _Resp(matched)
                rows = [dict(r) for r in self._store.values() if self._matches(r)]
                if self._order_col:
                    rows.sort(key=lambda r: r.get(self._order_col) or "", reverse=self._order_desc)
                if self._limit_val is not None:
                    rows = rows[: self._limit_val]
                return _Resp(rows)

    def table(self, name: str):
        if name == "email_drafts":
            return self._Query(self.drafts, "draft_id", self._lock)
        return self._Query(self.tasks, "task_id", self._lock)


def _draft_llm() -> ScriptedLLM:
    return ScriptedLLM(
        [
            AIMessage(content="1. Draft outreach email\n2. Pause for approval"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_email",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["aarav.demo@example.com"],
                            "subject": "Backend Role Interview",
                            "body": "Hello Aarav, we would love to invite you to the next round. Reply to opt out.",
                        },
                    }
                ],
            ),
        ]
    )


def _setup_api(db: ThreadSafeTableDB, tmp_path: Path, user_id: str = "user-a") -> tuple[TestClient, Path]:
    sqlite_path = tmp_path / "api_must_never_open.sqlite"
    api_runner = TaskRunner(checkpoint_db_path=sqlite_path, enable_checkpointer=False)
    app = create_app(runner_override=api_runner)
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id=user_id, email=f"{user_id}@example.com")
    return TestClient(app), sqlite_path


def test_full_async_approve_flow_across_worker_restart_without_api_sqlite(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker_checkpoints.sqlite"

    client, api_sqlite = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    # 1. API submits task asynchronously (202, no SQLite).
    created = client.post("/tasks", json={"prompt": "Draft an email to Aarav about the backend role"})
    assert created.status_code == 202
    task_id = created.json()["task_id"]
    assert created.json()["status"] == "queued"

    # 2. Worker 1 runs task up to approval_gate interrupt and pauses in SQLite.
    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    worker1 = TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="worker-1")
    assert worker1.run_once() == "awaiting_approval"
    runner1.close()

    draft_id = db.tasks[task_id]["pending_draft"]["draft_id"]
    assert db.tasks[task_id]["status"] == "awaiting_approval"
    assert repo.drafts[draft_id]["status"] == "pending_approval"

    # Exhaust attempts artificially to prove human decision still grants resume budget.
    db.tasks[task_id]["attempt_count"] = 3
    db.tasks[task_id]["max_attempts"] = 3

    # 3. User approves via API (202 Accepted, never opens SQLite).
    app_resp = client.post(
        f"/tasks/{task_id}/approve",
        json={"note": "Looks great"},
        headers={"Idempotency-Key": "approve-key-1"},
    )
    assert app_resp.status_code == 202
    assert app_resp.json()["status"] == "queued"
    assert app_resp.json()["pending_decision"] == "approved"
    assert app_resp.json()["approval_note"] == "Looks great"
    assert app_resp.json()["max_attempts"] > app_resp.json()["attempt_count"]
    assert not api_sqlite.exists()

    # 4. Worker 2 starts fresh from the same SQLite file and resumes the EXACT checkpoint.
    #    Approved resume routes deterministically to respond() without calling the LLM again,
    #    so contradictory LLM text cannot override authoritative approval state.
    llm2 = ScriptedLLM([AIMessage(content="Status: pending_approval (awaiting human approval)")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=worker_sqlite)
    worker2 = TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="worker-2")
    assert worker2.run_once() == "completed"
    runner2.close()

    assert llm2.calls == 0
    assert db.tasks[task_id]["status"] == "completed"
    assert db.tasks[task_id]["completed_at"] is not None
    assert db.tasks[task_id]["pending_draft"]["status"] == "approved"
    assert db.tasks[task_id]["pending_draft"]["note"] == "Looks great"
    assert db.tasks[task_id]["tool_calls"][0]["status"] == "approved"
    result_text = db.tasks[task_id]["result"]
    assert "approved" in result_text.lower()
    assert "finalized" in result_text.lower()
    assert "not sent" in result_text.lower()
    assert "pending_approval" not in result_text.lower()
    assert "awaiting human approval" not in result_text.lower()
    assert draft_id in result_text
    assert "aarav.demo@example.com" in result_text
    assert "Looks great" in result_text
    assert repo.drafts[draft_id]["status"] == "approved"
    assert repo.drafts[draft_id]["note"] == "Looks great"
    assert not api_sqlite.exists()


def test_full_async_reject_flow_across_worker_restart(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker_checkpoints.sqlite"

    client, api_sqlite = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    task_id = client.post("/tasks", json={"prompt": "Draft an email to Aarav"}).json()["task_id"]

    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    worker1 = TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="worker-1")
    assert worker1.run_once() == "awaiting_approval"
    runner1.close()
    draft_id = db.tasks[task_id]["pending_draft"]["draft_id"]

    rej_resp = client.post(f"/tasks/{task_id}/reject", json={"note": "Change subject line"})
    assert rej_resp.status_code == 202
    assert rej_resp.json()["status"] == "queued"
    assert rej_resp.json()["pending_decision"] == "rejected"

    # Reject goes straight to respond node without calling Ollama again!
    llm2 = ScriptedLLM([AIMessage(content="SHOULD NOT BE CALLED")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=worker_sqlite)
    worker2 = TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="worker-2")
    assert worker2.run_once() == "rejected"
    runner2.close()

    assert llm2.calls == 0
    assert db.tasks[task_id]["status"] == "rejected"
    assert db.tasks[task_id]["completed_at"] is not None
    assert db.tasks[task_id]["pending_draft"] is None
    assert "discarded" in db.tasks[task_id]["result"].lower()
    assert "Change subject line" in db.tasks[task_id]["result"]
    assert repo.drafts[draft_id]["status"] == "rejected"
    assert repo.drafts[draft_id]["note"] == "Change subject line"
    assert not api_sqlite.exists()


def test_duplicate_requests_conflicts_auth_and_invalid_states(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    task_id = client.post("/tasks", json={"prompt": "Draft email to Aarav"}).json()["task_id"]

    # Invalid state: cannot approve/reject while queued.
    assert client.post(f"/tasks/{task_id}/approve", json={}).status_code == 409
    assert client.post(f"/tasks/{task_id}/reject", json={}).status_code == 409

    # Pause task at approval_gate.
    llm_draft = _draft_llm()
    runner = TaskRunner(llm_factory=lambda _tools: llm_draft, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner, worker_id="w1").run_once() == "awaiting_approval"
    runner.close()

    # Cross-user isolation: User B cannot approve or reject User A's task.
    client.app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-b", email="b@example.com")
    assert client.post(f"/tasks/{task_id}/approve", json={}).status_code == 404
    assert client.post(f"/tasks/{task_id}/reject", json={}).status_code == 404

    # Back to User A: approve once, replay idempotently, reject conflicts.
    client.app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    r1 = client.post(f"/tasks/{task_id}/approve", json={"note": "OK"}, headers={"Idempotency-Key": "k1"})
    assert r1.status_code == 202
    assert r1.headers.get("X-Idempotent-Replay") is None

    r2 = client.post(f"/tasks/{task_id}/approve", json={"note": "OK"}, headers={"Idempotency-Key": "k1"})
    assert r2.status_code == 202
    assert r2.headers.get("X-Idempotent-Replay") == "true"

    # Reusing same idempotency key with opposite decision conflicts.
    r3 = client.post(f"/tasks/{task_id}/reject", json={}, headers={"Idempotency-Key": "k1"})
    assert r3.status_code == 409

    # Opposite decision without key also conflicts.
    r4 = client.post(f"/tasks/{task_id}/reject", json={})
    assert r4.status_code == 409

    # Key length validation.
    assert client.post(f"/tasks/{task_id}/approve", json={}, headers={"Idempotency-Key": "x" * 129}).status_code == 422


def test_concurrent_approve_vs_reject_allows_exactly_one_winner(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    api_runner = TaskRunner(enable_checkpointer=False)
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    task_doc, _ = api_runner.submit_task(prompt="Draft email to Aarav", user_id="user-a")
    task_id = task_doc["task_id"]

    llm_w = _draft_llm()
    w_runner = TaskRunner(llm_factory=lambda _tools: llm_w, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=w_runner, worker_id="w1").run_once() == "awaiting_approval"
    w_runner.close()

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def _decide(decision: str) -> None:
        barrier.wait()
        out, _ = api_runner.submit_approval_decision(task_id=task_id, decision=decision, user_id="user-a")
        with lock:
            outcomes.append(out)

    t1 = threading.Thread(target=_decide, args=("approved",))
    t2 = threading.Thread(target=_decide, args=("rejected",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(outcomes) == ["conflict", "ok"]
    assert db.tasks[task_id]["status"] == "queued"
    assert db.tasks[task_id]["pending_decision"] in ("approved", "rejected")


def test_cancel_vs_approve_race_never_overwrites_cancelled_task(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    # Case 1: Cancelled before approve -> approve returns 409.
    t1 = client.post("/tasks", json={"prompt": "Draft email 1"}).json()["task_id"]
    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once() == "awaiting_approval"
    assert client.post(f"/tasks/{t1}/cancel").status_code == 200
    assert client.post(f"/tasks/{t1}/approve", json={}).status_code == 409

    # Case 2: Approved, then cancelled while worker resumes -> fenced update prevents completion!
    t2 = client.post("/tasks", json={"prompt": "Draft email 2"}).json()["task_id"]
    llm2 = _draft_llm()
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="w1").run_once() == "awaiting_approval"
    draft_id = db.tasks[t2]["pending_draft"]["draft_id"]
    assert client.post(f"/tasks/{t2}/approve", json={"note": "Ship it"}).status_code == 202

    resume_llm = ScriptedLLM([AIMessage(content="Should never be called on approved resume.")])
    runner3 = TaskRunner(llm_factory=lambda _tools: resume_llm, checkpoint_db_path=worker_sqlite)

    orig_exec = runner3.execute_claimed_task

    def _exec_then_cancel(task_doc, guard=None):
        result = orig_exec(task_doc, guard=guard)
        # Cancel in DB right as worker finishes resuming, before fenced completion UPDATE.
        db.tasks[t2]["status"] = "cancelled"
        db.tasks[t2]["worker_id"] = None
        db.tasks[t2]["lease_token"] = None
        return result

    runner3.execute_claimed_task = _exec_then_cancel
    outcome = TaskWorker(queue=q, repository=repo, runner=runner3, worker_id="w2", heartbeat_interval_seconds=10.0).run_once()
    runner1.close()
    runner2.close()
    runner3.close()

    assert outcome == "cancelled"
    assert db.tasks[t2]["status"] == "cancelled"
    assert repo.drafts[draft_id]["status"] == "pending_approval"  # NOT promoted to approved!
    # Re-calling approve on cancelled task must return 409 (not replay).
    assert client.post(f"/tasks/{t2}/approve", json={}).status_code == 409


def test_crash_recovery_after_checkpoint_resume_avoids_duplicate_llm_call(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    task_id = client.post("/tasks", json={"prompt": "Draft email to Aarav"}).json()["task_id"]

    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once() == "awaiting_approval"
    runner1.close()

    assert client.post(f"/tasks/{task_id}/approve", json={"note": "Approved"}).status_code == 202

    # Simulate Worker 2 finishing Command(resume=...) in SQLite and crashing BEFORE updating Postgres.
    llm_resume = ScriptedLLM([AIMessage(content="Final summary after resume (not sent).")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm_resume, checkpoint_db_path=worker_sqlite)
    resumed_doc = runner2.execute_claimed_task(db.tasks[task_id], guard=ExecutionGuard())
    assert resumed_doc["status"] == "completed"
    runner2.close()

    # Worker 3 picks up still-'queued' row from Postgres -> recovers straight from SQLite!
    llm_unused = ScriptedLLM([AIMessage(content="MUST NOT BE CALLED")])
    runner3 = TaskRunner(llm_factory=lambda _tools: llm_unused, checkpoint_db_path=worker_sqlite)
    outcome = TaskWorker(queue=q, repository=repo, runner=runner3, worker_id="w3").run_once()
    runner3.close()

    assert outcome == "completed"
    assert llm_unused.calls == 0
    assert db.tasks[task_id]["status"] == "completed"
    assert "not sent" in db.tasks[task_id]["result"].lower()


def test_missing_checkpoint_on_resume_fails_permanently_without_restarting(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    empty_sqlite = tmp_path / "empty.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    db.tasks["task_lost"] = {
        "task_id": "task_lost",
        "session_id": "sess_lost",
        "user_id": "user-a",
        "prompt": "Draft email to Aarav",
        "status": "awaiting_approval",
        "attempt_count": 1,
        "max_attempts": 3,
        "pending_draft": {
            "draft_id": "d_lost",
            "task_id": "task_lost",
            "recipients": ["aarav.demo@example.com"],
            "subject": "Lost",
            "body": "Body text long enough for validation.",
            "status": "pending_approval",
            "note": None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        },
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }

    assert client.post("/tasks/task_lost/approve", json={}).status_code == 202

    llm_never = ScriptedLLM([AIMessage(content="MUST NOT RESTART")])
    runner = TaskRunner(llm_factory=lambda _tools: llm_never, checkpoint_db_path=empty_sqlite)
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)
    outcome = TaskWorker(queue=q, repository=repo, runner=runner, worker_id="w1").run_once()
    runner.close()

    assert outcome == "failed"
    assert llm_never.calls == 0  # Workflow was NOT restarted!
    assert db.tasks["task_lost"]["status"] == "failed"
    assert db.tasks["task_lost"]["failure_type"] == "permanent"
    assert "checkpoint is missing" in db.tasks["task_lost"]["error"].lower()


def test_graceful_shutdown_during_resume_preserves_decision_and_attempt_budget(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = FakeRepo(db.tasks)

    task_id = client.post("/tasks", json={"prompt": "Draft email to Aarav"}).json()["task_id"]
    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once() == "awaiting_approval"
    runner1.close()

    assert client.post(f"/tasks/{task_id}/approve", json={"note": "Keep me"}).status_code == 202
    attempts_before = db.tasks[task_id]["attempt_count"]

    shutdown_event = threading.Event()

    class SlowResumeRunner:
        def execute_claimed_task(self, _doc, guard: ExecutionGuard | None = None):
            assert guard is not None
            shutdown_event.set()
            while not guard.is_aborted:
                time.sleep(0.01)
            guard.check()

    worker = TaskWorker(
        queue=q,
        repository=repo,
        runner=SlowResumeRunner(),  # type: ignore[arg-type]
        worker_id="w2",
        shutdown_event=shutdown_event,
        shutdown_grace_seconds=0.1,
        drain_seconds=1.0,
        heartbeat_interval_seconds=10.0,
    )
    assert worker.run_once() == "released"
    assert db.tasks[task_id]["status"] == "queued"
    assert db.tasks[task_id]["pending_decision"] == "approved"
    assert db.tasks[task_id]["approval_note"] == "Keep me"
    assert db.tasks[task_id]["attempt_count"] == attempts_before


def test_migration_003_files_exist_and_safe():
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    up_sql = (migrations_dir / "003_approval_resume.up.sql").read_text(encoding="utf-8")
    down_sql = (migrations_dir / "003_approval_resume.down.sql").read_text(encoding="utf-8")
    assert "pending_decision" in up_sql
    assert "approval_idempotency_key" in up_sql
    assert "idx_tasks_pending_resumes" in up_sql
    assert "DROP COLUMN IF EXISTS pending_decision" in down_sql


class AuditFakeRepo(FakeRepo):
    def list_pending_audit_drafts(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(d)
                for d in self.drafts.values()
                if d.get("status") == "pending_approval"
            ][:limit]


def test_crash_before_checkpoint_persistence_reruns_llm(tmp_path: Path, monkeypatch):
    """Explicitly verifies at-least-once semantics on the BEFORE-commit side of the checkpoint boundary."""
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = AuditFakeRepo(db.tasks)

    task_id = client.post("/tasks", json={"prompt": "List open jobs"}).json()["task_id"]

    # Attempt 1 crashes inside LLM call BEFORE LangGraph commits the node checkpoint.
    crash_llm = ScriptedLLM([ConnectionError("connection dropped mid-generation")])
    runner1 = TaskRunner(llm_factory=lambda _tools: crash_llm, checkpoint_db_path=worker_sqlite)
    outcome1 = TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once()
    runner1.close()
    assert outcome1 == "retrying"
    assert crash_llm.calls == 1

    # Make retry immediately due and restart worker -> LLM MUST be called again because
    # no checkpoint was committed before the crash (at-least-once, not exactly-once).
    db.tasks[task_id]["next_retry_at"] = None
    retry_llm = ScriptedLLM([AIMessage(content="Open jobs listed on retry.")])
    runner2 = TaskRunner(llm_factory=lambda _tools: retry_llm, checkpoint_db_path=worker_sqlite)
    outcome2 = TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="w2").run_once()
    runner2.close()

    assert outcome2 == "completed"
    assert retry_llm.calls >= 1  # Executed again because prior crash happened before checkpoint commit!
    assert db.tasks[task_id]["status"] == "completed"


def test_rejected_draft_audit_recovers_after_worker_crash(tmp_path: Path, monkeypatch):
    """Simulates a crash right after fenced UPDATE tasks (status='rejected', pending_draft=NULL)
    and BEFORE email_drafts upsert; restarted worker reconciles email_drafts without RAM state."""
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)

    class CrashOnFinalDraftUpsertRepo(AuditFakeRepo):
        def __init__(self, tasks):
            super().__init__(tasks)
            self.fail_rejected = True

        def upsert_draft(self, draft: dict[str, Any]) -> None:
            if self.fail_rejected and draft.get("status") == "rejected":
                raise RuntimeError("simulated crash before email_drafts update")
            super().upsert_draft(draft)

    repo = CrashOnFinalDraftUpsertRepo(db.tasks)
    task_id = client.post("/tasks", json={"prompt": "Draft email to Aarav"}).json()["task_id"]

    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once() == "awaiting_approval"
    runner1.close()
    draft_id = db.tasks[task_id]["pending_draft"]["draft_id"]
    assert repo.drafts[draft_id]["status"] == "pending_approval"

    assert client.post(f"/tasks/{task_id}/reject", json={"note": "Fix greeting"}).status_code == 202

    # Worker 2 commits tasks.status='rejected' + pending_draft=NULL, then crashes on email_drafts upsert.
    llm2 = ScriptedLLM([AIMessage(content="UNUSED")])
    runner2 = TaskRunner(llm_factory=lambda _tools: llm2, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner2, worker_id="w2").run_once() == "rejected"
    assert db.tasks[task_id]["status"] == "rejected"
    assert db.tasks[task_id]["pending_draft"] is None
    assert repo.drafts[draft_id]["status"] == "pending_approval"  # Simulate missed audit update!

    # Verify original draft payload is ALSO recoverable from historical SQLite checkpoints!
    hist_draft = runner2.recover_draft_from_checkpoint_history(task_id)
    assert hist_draft is not None
    assert hist_draft["draft_id"] == draft_id
    assert hist_draft["recipients"] == ["aarav.demo@example.com"]
    runner2.close()

    # Worker 3 starts fresh (no shared RAM) and reconciles email_drafts automatically on run_once().
    repo.fail_rejected = False
    runner3 = TaskRunner(llm_factory=lambda _tools: ScriptedLLM([]), checkpoint_db_path=worker_sqlite)
    worker3 = TaskWorker(queue=q, repository=repo, runner=runner3, worker_id="w3")
    assert worker3.run_once() == "idle"
    runner3.close()

    assert repo.drafts[draft_id]["status"] == "rejected"
    assert repo.drafts[draft_id]["note"] == "Fix greeting"
    assert repo.drafts[draft_id]["recipients"] == ["aarav.demo@example.com"]


def test_cancelled_approval_task_blocks_manual_retry_with_409(tmp_path: Path, monkeypatch):
    db = ThreadSafeTableDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: db)
    worker_sqlite = tmp_path / "worker.sqlite"

    client, _ = _setup_api(db, tmp_path, user_id="user-a")
    q = InMemoryLeaseQueue(db.tasks)
    repo = AuditFakeRepo(db.tasks)

    # 1. Task cancelled after approval decision -> manual retry MUST return 409.
    t_approval = client.post("/tasks", json={"prompt": "Draft email to Aarav"}).json()["task_id"]
    llm1 = _draft_llm()
    runner1 = TaskRunner(llm_factory=lambda _tools: llm1, checkpoint_db_path=worker_sqlite)
    assert TaskWorker(queue=q, repository=repo, runner=runner1, worker_id="w1").run_once() == "awaiting_approval"
    runner1.close()

    assert client.post(f"/tasks/{t_approval}/approve", json={"note": "Old decision"}).status_code == 202
    assert client.post(f"/tasks/{t_approval}/cancel").status_code == 200

    blocked = client.post(f"/tasks/{t_approval}/retry")
    assert blocked.status_code == 409
    assert "approval decision" in blocked.json()["detail"].lower()
    assert db.tasks[t_approval]["status"] == "cancelled"

    # 2. Ordinary cancelled task (no approval decision) can still be manually retried with 202.
    t_plain = client.post("/tasks", json={"prompt": "List open jobs"}).json()["task_id"]
    assert client.post(f"/tasks/{t_plain}/cancel").status_code == 200
    ok_retry = client.post(f"/tasks/{t_plain}/retry")
    assert ok_retry.status_code == 202
    assert ok_retry.json()["status"] == "queued"

