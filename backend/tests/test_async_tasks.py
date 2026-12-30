from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.main import create_app
from app.tasks.repository import TaskRepository
from app.tasks.state_machine import (
    InvalidTransitionError,
    TASK_STATUSES,
    TERMINAL_STATUSES,
    can_transition,
    validate_transition,
)


class FakeResp:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class FakeQuery:
    def __init__(self, store: dict[str, dict[str, Any]], history: list[tuple[str, str | None]] | None = None) -> None:
        self._store = store
        self._history = history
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

    def update(self, updates: dict[str, Any]):
        self._op = "update"
        self._payload = dict(updates)
        return self

    def eq(self, col: str, val: Any):
        self._filters.append((col, val))
        return self

    def order(self, col: str, desc: bool = False):
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, n: int):
        self._limit_val = n
        return self

    def execute(self) -> FakeResp:
        if self._op == "insert" and self._payload is not None:
            task_id = self._payload["task_id"]
            self._store[task_id] = dict(self._payload)
            if self._history is not None:
                self._history.append(("insert", self._payload.get("status")))
            return FakeResp([dict(self._store[task_id])])

        if self._op == "update" and self._payload is not None:
            matched: list[dict[str, Any]] = []
            for row in self._store.values():
                if all(row.get(c) == v for c, v in self._filters):
                    row.update(self._payload)
                    matched.append(dict(row))
                    if self._history is not None:
                        self._history.append(("update", self._payload.get("status")))
            return FakeResp(matched)

        rows = [
            dict(r)
            for r in self._store.values()
            if all(r.get(c) == v for c, v in self._filters)
        ]
        if self._order_col is not None:
            rows.sort(key=lambda r: r.get(self._order_col) or "", reverse=self._order_desc)
        if self._limit_val is not None:
            rows = rows[: self._limit_val]
        return FakeResp(rows)


class FakeDB:
    def __init__(self, track_history: bool = False) -> None:
        self.tasks: dict[str, dict[str, Any]] = {}
        self.history: list[tuple[str, str | None]] = [] if track_history else []

    def table(self, name: str) -> FakeQuery:
        assert name == "tasks"
        return FakeQuery(self.tasks, self.history)


def _setup_app(monkeypatch, authenticated: bool = True) -> tuple[TestClient, FakeDB]:
    fake_db = FakeDB(track_history=True)
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    runner = TaskRunner(llm_factory=lambda _tools: None, checkpointer=InMemorySaver())
    app = create_app(runner_override=runner)
    if authenticated:
        app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-1", email="u1@example.com")
    return TestClient(app), fake_db


# ---------- State machine tests ----------


def test_state_machine_contains_all_required_statuses():
    expected = {
        "pending",
        "queued",
        "running",
        "awaiting_approval",
        "completed",
        "rejected",
        "failed",
        "retrying",
        "cancelled",
    }
    assert TASK_STATUSES == expected
    assert TERMINAL_STATUSES == {"completed", "rejected", "failed", "cancelled"}


@pytest.mark.parametrize(
    "current,target",
    [
        ("pending", "queued"),
        ("pending", "cancelled"),
        ("queued", "running"),
        ("queued", "cancelled"),
        ("running", "awaiting_approval"),
        ("running", "completed"),
        ("running", "retrying"),
        ("running", "failed"),
        ("running", "cancelled"),
        ("awaiting_approval", "queued"),
        ("awaiting_approval", "rejected"),
        ("retrying", "queued"),
        ("retrying", "running"),
        ("failed", "queued"),
        ("cancelled", "queued"),
    ],
)
def test_valid_transitions_allowed(current, target):
    assert can_transition(current, target) is True
    validate_transition(current, target)


@pytest.mark.parametrize(
    "current,target",
    [
        ("pending", "completed"),
        ("queued", "completed"),
        ("completed", "running"),
        ("completed", "queued"),
        ("completed", "cancelled"),
        ("rejected", "queued"),
        ("rejected", "running"),
        ("failed", "running"),
        ("cancelled", "running"),
        ("unknown", "queued"),
        ("queued", "nonexistent"),
    ],
)
def test_invalid_transitions_rejected(current, target):
    assert can_transition(current, target) is False
    with pytest.raises(InvalidTransitionError):
        validate_transition(current, target)


# ---------- Async submission (HTTP 202) & idempotency ----------


def test_post_tasks_returns_202_persists_pending_then_queued(monkeypatch):
    client, fake_db = _setup_app(monkeypatch)

    resp = client.post("/tasks", json={"prompt": "List all open job postings."})
    assert resp.status_code == 202
    assert resp.headers.get("X-Idempotent-Replay") is None

    body = resp.json()
    assert body["task_id"].startswith("task_")
    assert body["user_id"] == "user-1"
    assert body["status"] == "queued"
    assert body["queued_at"] is not None
    assert body["attempt_count"] == 0
    assert body["max_attempts"] == 3
    assert body["result"] is None

    # Verify PENDING was persisted first, then transitioned to QUEUED.
    assert fake_db.history == [("insert", "pending"), ("update", "queued")]


def test_idempotency_key_deduplicates_per_user_only(monkeypatch):
    client, fake_db = _setup_app(monkeypatch)

    r1 = client.post(
        "/tasks",
        json={"prompt": "Find Python candidates"},
        headers={"Idempotency-Key": "req-abc-123"},
    )
    assert r1.status_code == 202
    task1 = r1.json()
    assert task1["idempotency_key"] == "req-abc-123"
    assert r1.headers.get("X-Idempotent-Replay") is None

    # Same user + same key (via header) replays the existing task.
    r2 = client.post(
        "/tasks",
        json={"prompt": "Different prompt ignored on replay"},
        headers={"Idempotency-Key": "req-abc-123"},
    )
    assert r2.status_code == 202
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    assert r2.json()["task_id"] == task1["task_id"]

    # Same user + same key (via body field) also replays.
    r3 = client.post(
        "/tasks",
        json={"prompt": "Find Python candidates", "idempotency_key": "req-abc-123"},
    )
    assert r3.status_code == 202
    assert r3.headers.get("X-Idempotent-Replay") == "true"
    assert r3.json()["task_id"] == task1["task_id"]

    # Different user with the same key gets an independent task.
    client.app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-2", email="u2@example.com")
    r4 = client.post(
        "/tasks",
        json={"prompt": "Find Python candidates"},
        headers={"Idempotency-Key": "req-abc-123"},
    )
    assert r4.status_code == 202
    assert r4.headers.get("X-Idempotent-Replay") is None
    assert r4.json()["task_id"] != task1["task_id"]
    assert len(fake_db.tasks) == 2


def test_idempotency_key_length_validation(monkeypatch):
    client, _ = _setup_app(monkeypatch)
    resp = client.post(
        "/tasks",
        json={"prompt": "List jobs"},
        headers={"Idempotency-Key": "x" * 129},
    )
    assert resp.status_code == 422


# ---------- Repository optimistic guard ----------


def test_repository_optimistic_status_guard():
    fake_db = FakeDB()
    repo = TaskRepository(db_provider=lambda: fake_db)
    repo.create({"task_id": "t1", "user_id": "u1", "status": "queued"})

    assert repo.update("t1", {"status": "running"}, expected_status="pending", user_id="u1") is None
    assert fake_db.tasks["t1"]["status"] == "queued"

    updated = repo.update("t1", {"status": "running"}, expected_status="queued", user_id="u1")
    assert updated is not None
    assert updated["status"] == "running"


# ---------- Cancel, Retry, Filter & Auth ----------


def test_cancel_and_retry_lifecycle(monkeypatch):
    client, fake_db = _setup_app(monkeypatch)

    created = client.post("/tasks", json={"prompt": "List open roles"}).json()
    task_id = created["task_id"]
    assert created["status"] == "queued"

    # Retrying a queued task is rejected.
    assert client.post(f"/tasks/{task_id}/retry").status_code == 409

    # Cancelling a queued task succeeds.
    cancelled_resp = client.post(f"/tasks/{task_id}/cancel")
    assert cancelled_resp.status_code == 200
    cancelled = cancelled_resp.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelled_at"] is not None

    # Cancelling again returns 409.
    assert client.post(f"/tasks/{task_id}/cancel").status_code == 409

    # Retrying a cancelled task re-queues it with 202.
    retry_resp = client.post(f"/tasks/{task_id}/retry")
    assert retry_resp.status_code == 202
    retried = retry_resp.json()
    assert retried["status"] == "queued"
    assert retried["cancelled_at"] is None
    assert retried["error"] is None

    # Completed task cannot be cancelled or retried.
    fake_db.tasks[task_id]["status"] = "completed"
    assert client.post(f"/tasks/{task_id}/cancel").status_code == 409
    assert client.post(f"/tasks/{task_id}/retry").status_code == 409

    # Failed task can be retried and clears previous error/result.
    fake_db.tasks[task_id]["status"] = "failed"
    fake_db.tasks[task_id]["error"] = "Ollama timeout"
    fake_db.tasks[task_id]["result"] = "Previous failure"
    retry_failed = client.post(f"/tasks/{task_id}/retry")
    assert retry_failed.status_code == 202
    assert retry_failed.json()["status"] == "queued"
    assert retry_failed.json()["error"] is None
    assert retry_failed.json()["result"] is None


def test_list_tasks_status_filter(monkeypatch):
    client, fake_db = _setup_app(monkeypatch)
    t1 = client.post("/tasks", json={"prompt": "Task one"}).json()["task_id"]
    t2 = client.post("/tasks", json={"prompt": "Task two"}).json()["task_id"]
    fake_db.tasks[t2]["status"] = "completed"

    all_tasks = client.get("/tasks").json()
    assert len(all_tasks) == 2

    queued_only = client.get("/tasks?status=queued").json()
    assert [t["task_id"] for t in queued_only] == [t1]

    completed_only = client.get("/tasks?status=completed").json()
    assert [t["task_id"] for t in completed_only] == [t2]

    invalid_status = client.get("/tasks?status=bogus")
    assert invalid_status.status_code == 422


def test_cancel_and_retry_require_auth(monkeypatch):
    client, _ = _setup_app(monkeypatch, authenticated=False)
    assert client.post("/tasks/task_abc/cancel").status_code == 401
    assert client.post("/tasks/task_abc/retry").status_code == 401
