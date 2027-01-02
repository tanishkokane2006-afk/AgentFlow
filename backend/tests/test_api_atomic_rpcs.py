from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.config import settings
from app.db import DatabaseError
from app.main import create_app


def _task_row(task_id: str = "task_rpc1", status: str = "queued", **extra) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "task_id": task_id,
        "session_id": "sess_rpc",
        "user_id": "user-a",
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
        "created_at": now,
        "updated_at": now,
    }
    doc.update(extra)
    return doc


class _FakeRpcCall:
    def __init__(self, result: Any) -> None:
        self._result = result

    def execute(self):
        if isinstance(self._result, Exception):
            raise self._result

        class _Resp:
            def __init__(self, data):
                self.data = data

        return _Resp(self._result)


class RecordingRpcDB:
    """Mock DB that records RPC calls and FORBIDS any REST .table() fallback."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.table_calls: int = 0

    def rpc(self, name: str, params: dict[str, Any]):
        self.rpc_calls.append((name, dict(params)))
        return _FakeRpcCall(self._handler(name, params))

    def table(self, name: str):
        self.table_calls += 1
        raise AssertionError(f"Unexpected REST fallback to table({name!r}) when use_atomic_rpcs=True!")


def _make_rpc_client(monkeypatch, handler) -> tuple[TestClient, RecordingRpcDB]:
    fake_db = RecordingRpcDB(handler)
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    runner = TaskRunner(enable_checkpointer=False, use_atomic_rpcs=True)
    app = create_app(runner_override=runner)
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    return TestClient(app, raise_server_exceptions=False), fake_db


def test_atomic_rpcs_flag_defaults_false():
    assert settings.api_use_atomic_rpcs is False


def test_submit_task_uses_create_task_with_outbox_rpc_and_replay_header(monkeypatch):
    def handler(name, params):
        assert name == "create_task_with_outbox"
        is_replay = params["p_idempotency_key"] == "dup-key"
        return [{"task_row": _task_row("task_fixed", "queued", idempotency_key=params["p_idempotency_key"]), "is_replay": is_replay}]

    client, db = _make_rpc_client(monkeypatch, handler)

    r1 = client.post("/tasks", json={"prompt": "List jobs"}, headers={"Idempotency-Key": "new-key"})
    assert r1.status_code == 202
    assert r1.headers.get("X-Idempotent-Replay") is None
    assert r1.json()["task_id"] == "task_fixed"

    r2 = client.post("/tasks", json={"prompt": "List jobs"}, headers={"Idempotency-Key": "dup-key"})
    assert r2.status_code == 202
    assert r2.headers.get("X-Idempotent-Replay") == "true"

    assert len(db.rpc_calls) == 2
    assert db.rpc_calls[0][1]["p_user_id"] == "user-a"
    assert db.table_calls == 0


@pytest.mark.parametrize(
    "rpc_outcome,expected_status,expect_replay",
    [
        ("ok", 202, False),
        ("replay", 202, True),
        ("conflict", 409, False),
        ("invalid_state", 409, False),
        ("not_found", 404, False),
    ],
)
def test_approve_and_reject_map_atomic_rpc_outcomes(monkeypatch, rpc_outcome, expected_status, expect_replay):
    def handler(name, params):
        assert name == "submit_task_approval_atomic"
        row = None if rpc_outcome == "not_found" else _task_row(params["p_task_id"], "queued", pending_decision=params["p_decision"])
        return [{"outcome": rpc_outcome, "task_row": row}]

    client, db = _make_rpc_client(monkeypatch, handler)
    resp = client.post(
        "/tasks/task_1/approve",
        json={"note": "Looks good"},
        headers={"Idempotency-Key": "k-1"},
    )
    assert resp.status_code == expected_status
    assert (resp.headers.get("X-Idempotent-Replay") == "true") is expect_replay
    assert db.rpc_calls[0][1]["p_decision"] == "approved"
    assert db.rpc_calls[0][1]["p_idempotency_key"] == "k-1"
    assert db.table_calls == 0


def test_cancel_and_retry_map_atomic_rpc_outcomes(monkeypatch):
    def handler(name, params):
        if name == "cancel_task_atomic":
            return [{"outcome": "ok", "task_row": _task_row(params["p_task_id"], "cancelled")}]
        if name == "retry_task_atomic":
            if params["p_task_id"] == "task_blocked":
                return [{"outcome": "approval_retry_blocked", "task_row": _task_row("task_blocked", "cancelled", pending_decision="approved")}]
            return [{"outcome": "ok", "task_row": _task_row(params["p_task_id"], "queued")}]
        raise AssertionError(name)

    client, db = _make_rpc_client(monkeypatch, handler)
    assert client.post("/tasks/task_c/cancel").status_code == 200
    assert client.post("/tasks/task_r/retry").status_code == 202

    blocked = client.post("/tasks/task_blocked/retry")
    assert blocked.status_code == 409
    assert "approval decision" in blocked.json()["detail"].lower()
    assert db.table_calls == 0


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/tasks", {"prompt": "List jobs"}),
        ("POST", "/tasks/task_1/approve", {"note": "ok"}),
        ("POST", "/tasks/task_1/cancel", None),
        ("POST", "/tasks/task_1/retry", None),
    ],
)
def test_rpc_failure_never_falls_back_to_rest(monkeypatch, method, path, body):
    def fail_handler(_name, _params):
        return DatabaseError("RPC unavailable")

    client, db = _make_rpc_client(monkeypatch, fail_handler)
    resp = client.request(method, path, json=body)
    assert resp.status_code == 503
    assert len(db.rpc_calls) == 1
    assert db.table_calls == 0


def test_empty_rpc_response_raises_without_rest_fallback(monkeypatch):
    client, db = _make_rpc_client(monkeypatch, lambda _name, _params: [])
    resp = client.post("/tasks", json={"prompt": "List jobs"})
    assert resp.status_code == 500
    assert len(db.rpc_calls) == 1
    assert db.table_calls == 0


def test_atomic_audit_warning_emitted_only_when_flag_false(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="agentflow.api"):
        create_app(runner_override=TaskRunner(enable_checkpointer=False, use_atomic_rpcs=False))
    assert any("API_USE_ATOMIC_RPCS is false" in rec.message for rec in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agentflow.api"):
        create_app(runner_override=TaskRunner(enable_checkpointer=False, use_atomic_rpcs=True))
    assert not any("API_USE_ATOMIC_RPCS is false" in rec.message for rec in caplog.records)
