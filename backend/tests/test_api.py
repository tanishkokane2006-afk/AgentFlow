from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest
from supabase_auth.errors import AuthApiError, AuthError

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.main import create_app


class FakeResp:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class InMemoryTableQuery:
    def __init__(self, store: dict[str, dict[str, Any]], key_field: str) -> None:
        self._store = store
        self._key_field = key_field
        self._rows: list[dict[str, Any]] | None = None
        self._op: str = "select"
        self._payload: dict[str, Any] | None = None
        self._filters: list[tuple[str, Any]] = []
        self._order_col: str | None = None
        self._order_desc: bool = False
        self._limit_val: int | None = None

    def select(self, _cols: str):
        self._op = "select"
        self._rows = [dict(d) for d in self._store.values()]
        return self

    def insert(self, doc: dict[str, Any]):
        self._op = "insert"
        self._payload = dict(doc)
        return self

    def update(self, updates: dict[str, Any]):
        self._op = "update"
        self._payload = dict(updates)
        return self

    def upsert(self, doc: dict[str, Any], on_conflict: str | None = None):
        self._op = "upsert"
        self._key_field = on_conflict or self._key_field
        self._payload = dict(doc)
        return self

    def eq(self, col: str, val: Any):
        self._filters.append((col, val))
        if self._rows is not None:
            self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def is_(self, col: str, val: Any):
        target = None if val == "null" else val
        self._filters.append((col, target))
        if self._rows is not None:
            self._rows = [r for r in self._rows if r.get(col) is target]
        return self

    def in_(self, col: str, vals: list[Any]):
        s = set(vals)
        if self._rows is not None:
            self._rows = [r for r in self._rows if r.get(col) in s]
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
            key = self._payload[self._key_field]
            self._store[key] = dict(self._payload)
            return FakeResp([dict(self._store[key])])
        if self._op == "update" and self._payload is not None:
            matched: list[dict[str, Any]] = []
            for row in self._store.values():
                if all(row.get(col) == val for col, val in self._filters):
                    row.update(self._payload)
                    matched.append(dict(row))
            return FakeResp(matched)
        if self._op == "upsert" and self._payload is not None:
            key = self._payload[self._key_field]
            if key in self._store:
                self._store[key].update(self._payload)
            else:
                self._store[key] = dict(self._payload)
            return FakeResp([dict(self._store[key])])
        rows = list(self._rows or [])
        if self._order_col is not None:
            rows.sort(key=lambda r: r.get(self._order_col, ""), reverse=self._order_desc)
        if self._limit_val is not None:
            rows = rows[: self._limit_val]
        return FakeResp(rows)


class InMemorySupabase:
    def __init__(self) -> None:
        self.stores: dict[str, dict[str, dict[str, Any]]] = {
            "tasks": {},
            "email_drafts": {},
        }
        self.keys = {"tasks": "task_id", "email_drafts": "draft_id"}

    def table(self, name: str) -> InMemoryTableQuery:
        return InMemoryTableQuery(self.stores[name], self.keys[name])


class MockLLM:
    """Scripted LLM returning deterministic plan, tool call, and final responses."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self._idx = 0

    def invoke(self, _messages):
        if self._idx >= len(self._responses):
            return AIMessage(content="Done.")
        item = self._responses[self._idx]
        self._idx += 1
        if isinstance(item, Exception):
            raise item
        return item


def _make_client(
    scripted_responses: list[Any],
    monkeypatch,
    authenticated: bool = True,
    user: AuthUser | None = None,
) -> tuple[TestClient, InMemorySupabase]:
    from langgraph.checkpoint.memory import InMemorySaver

    fake_db = InMemorySupabase()
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    llm = MockLLM(scripted_responses)
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    app = create_app(runner_override=runner)
    if authenticated:
        active_user = user or AuthUser(id="user-aaa", email="alice@example.com")
        app.dependency_overrides[get_current_user] = lambda: active_user
    return TestClient(app), fake_db


def test_approve_email_draft_flow(monkeypatch):
    scripted = [
        AIMessage(content="1. Draft outreach email\n2. Wait for approval\n3. Summarize"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "name": "email_draft",
                    "args": {
                        "recipients": ["aarav.demo@example.com"],
                        "subject": "Shortlisted for Python Role",
                        "body": "Hello Aarav, you have been shortlisted for our Python Backend Engineer interview.",
                    },
                }
            ],
        ),
        AIMessage(content="The email draft has been approved and finalized (not sent)."),
    ]
    client, fake_db = _make_client(scripted, monkeypatch)
    runner = client.app.state.runner

    task = runner.start_task(
        prompt="Draft an email to Aarav about the Python role",
        session_id="sess_test",
        user_id="user-aaa",
    )
    assert task["status"] == "awaiting_approval"
    assert task["pending_draft"] is not None
    assert task["pending_draft"]["status"] == "pending_approval"
    assert task["tool_calls"][0]["tool_name"] == "email_draft"
    assert task["tool_calls"][0]["status"] == "pending_approval"

    task_id = task["task_id"]

    get_resp = client.get(f"/tasks/{task_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "awaiting_approval"

    approve_resp = client.post(f"/tasks/{task_id}/approve", json={"note": "Looks good"})
    assert approve_resp.status_code == 202
    queued_approval = approve_resp.json()
    assert queued_approval["status"] == "queued"
    assert queued_approval["pending_decision"] == "approved"
    assert queued_approval["approval_note"] == "Looks good"

    # Duplicate approve replays idempotently; opposite reject conflicts.
    replay_resp = client.post(f"/tasks/{task_id}/approve", json={"note": "Looks good"})
    assert replay_resp.status_code == 202
    assert replay_resp.headers.get("X-Idempotent-Replay") == "true"
    assert client.post(f"/tasks/{task_id}/reject", json={}).status_code == 409

    # Direct synchronous resume helper remains intact for direct runner tests.
    fake_db.stores["tasks"][task_id]["status"] = "awaiting_approval"
    fake_db.stores["tasks"][task_id]["pending_decision"] = None
    outcome, approved = runner.resolve_approval(
        task_id=task_id, decision="approved", note="Looks good", user_id="user-aaa"
    )
    assert outcome == "ok"
    assert approved is not None
    assert approved["status"] == "completed"
    assert approved["pending_draft"]["status"] == "approved"
    assert approved["pending_draft"]["note"] == "Looks good"
    assert approved["tool_calls"][0]["status"] == "approved"
    assert "finalized" in approved["result"].lower()

    draft_id = approved["pending_draft"]["draft_id"]
    assert fake_db.stores["email_drafts"][draft_id]["status"] == "approved"


def test_reject_email_draft_discards_draft(monkeypatch):
    scripted = [
        AIMessage(content="1. Draft email\n2. Request approval"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_2",
                    "name": "email_draft",
                    "args": {
                        "recipients": ["meera.sample@example.com"],
                        "subject": "Follow-up Email",
                        "body": "Hello Meera, this is a draft outreach email for review.",
                    },
                }
            ],
        ),
    ]
    client, fake_db = _make_client(scripted, monkeypatch)
    runner = client.app.state.runner

    task = runner.start_task(
        prompt="Draft a follow-up email to Meera",
        user_id="user-aaa",
    )
    assert task["status"] == "awaiting_approval"
    draft_id = task["pending_draft"]["draft_id"]

    reject_resp = client.post(
        f"/tasks/{task['task_id']}/reject",
        json={"note": "Tone needs editing"},
    )
    assert reject_resp.status_code == 202
    assert reject_resp.json()["status"] == "queued"
    assert reject_resp.json()["pending_decision"] == "rejected"
    assert reject_resp.json()["approval_note"] == "Tone needs editing"

    # Direct synchronous resume helper remains intact for direct runner tests.
    fake_db.stores["tasks"][task["task_id"]]["status"] = "awaiting_approval"
    fake_db.stores["tasks"][task["task_id"]]["pending_decision"] = None
    outcome, rejected = runner.resolve_approval(
        task_id=task["task_id"], decision="rejected", note="Tone needs editing", user_id="user-aaa"
    )
    assert outcome == "ok"
    assert rejected is not None
    assert rejected["status"] == "rejected"
    assert rejected["pending_draft"] is None
    assert rejected["tool_calls"][0]["status"] == "rejected"
    assert "discarded" in rejected["result"].lower()
    assert "Tone needs editing" in rejected["result"]
    assert fake_db.stores["email_drafts"][draft_id]["status"] == "rejected"


def test_ollama_down_returns_clean_error(monkeypatch):
    scripted = [ConnectionError("connection refused")]
    client, _ = _make_client(scripted, monkeypatch)
    runner = client.app.state.runner

    body = runner.start_task(prompt="List open jobs", user_id="user-aaa")
    assert body["status"] == "failed"
    assert "unreachable" in body["error"].lower()
    assert "Traceback" not in (body["result"] or "")


def test_validation_and_not_found(monkeypatch):
    client, _ = _make_client([], monkeypatch)
    assert client.post("/tasks", json={"prompt": "  "}).status_code == 422
    assert client.get("/tasks/does_not_exist").status_code == 404
    assert client.post("/tasks/does_not_exist/approve").status_code == 404
    assert client.post("/tasks/does_not_exist/reject").status_code == 404


def test_list_tasks_and_health(monkeypatch):
    scripted = [
        AIMessage(content="1. Answer user"),
        AIMessage(content="All set."),
    ]
    client, _ = _make_client(scripted, monkeypatch)
    client.post("/tasks", json={"prompt": "Say hello"})

    tasks_resp = client.get("/tasks")
    assert tasks_resp.status_code == 200
    assert len(tasks_resp.json()) == 1

    import app.main as main_mod
    monkeypatch.setattr(main_mod, "ping_supabase", lambda: (True, None))
    monkeypatch.setattr(main_mod, "check_ollama_health", lambda: (True, True, True, {"installed_models": ["qwen2.5:3b"]}))

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"
    assert health_resp.json()["database"] == "ok"


def test_checkpoint_missing_returns_clear_409_message(monkeypatch):
    client, fake_db = _make_client([], monkeypatch)
    runner = client.app.state.runner
    fake_db.stores["tasks"]["task_stale"] = {
        "task_id": "task_stale",
        "session_id": "sess_stale",
        "user_id": "user-aaa",
        "prompt": "Draft email",
        "status": "awaiting_approval",
        "pending_draft": {
            "draft_id": "draft_stale",
            "task_id": "task_stale",
            "recipients": ["aarav.demo@example.com"],
            "subject": "Hi",
            "body": "Body text long enough.",
            "status": "pending_approval",
            "note": None,
            "created_at": "2026-12-26T00:00:00+00:00",
            "updated_at": "2026-12-26T00:00:00+00:00",
        },
        "created_at": "2026-12-26T00:00:00+00:00",
        "updated_at": "2026-12-26T00:00:00+00:00",
    }
    # Direct runner still reports checkpoint_missing cleanly.
    outcome, _ = runner.resolve_approval("task_stale", decision="approved", note="Try approve", user_id="user-aaa")
    assert outcome == "checkpoint_missing"

    # API enqueues asynchronously without opening SQLite.
    resp = client.post("/tasks/task_stale/approve", json={"note": "Try approve"})
    assert resp.status_code == 202
    assert resp.json()["status"] == "queued"
    assert resp.json()["pending_decision"] == "approved"


def test_database_error_returns_clean_503(monkeypatch):
    from app.db import DatabaseError

    class BrokenRunner:
        def list_tasks(self, limit=30, user_id=None, status=None):
            raise DatabaseError("SUPABASE_SECRET_KEY is not configured in .env.")

    app = create_app(runner_override=BrokenRunner())
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="u1", email="u1@example.com")
    client = TestClient(app)
    resp = client.get("/tasks")
    assert resp.status_code == 503
    assert "SUPABASE_SECRET_KEY" in resp.json()["detail"]
    assert "Traceback" not in resp.text


def test_all_data_and_approval_endpoints_require_login(monkeypatch):
    client, _ = _make_client([], monkeypatch, authenticated=False)
    assert client.get("/auth/me").status_code == 401
    assert client.get("/tasks").status_code == 401
    assert client.get("/tasks/task_123").status_code == 401
    assert client.post("/tasks", json={"prompt": "List open jobs"}).status_code == 401
    assert client.post("/tasks/task_123/approve", json={}).status_code == 401
    assert client.post("/tasks/task_123/reject", json={}).status_code == 401

    # Invalid bearer token is also rejected.
    bad = client.get("/tasks", headers={"Authorization": "Bearer not-a-real-jwt"})
    assert bad.status_code in (401, 503)

    # Health check stays public (returns no user data).
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "ping_supabase", lambda: (True, None))
    monkeypatch.setattr(main_mod, "check_ollama_health", lambda: (True, True, True, {}))
    assert client.get("/health").status_code == 200


def test_users_cannot_access_or_approve_other_users_tasks(monkeypatch):
    scripted = [
        AIMessage(content="1. Draft email"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_owner",
                    "name": "email_draft",
                    "args": {
                        "recipients": ["aarav.demo@example.com"],
                        "subject": "Owner Check",
                        "body": "Hello Aarav, testing task ownership isolation.",
                    },
                }
            ],
        ),
    ]
    from langgraph.checkpoint.memory import InMemorySaver

    fake_db = InMemorySupabase()
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    llm = MockLLM(scripted)
    runner = TaskRunner(llm_factory=lambda _tools: llm, checkpointer=InMemorySaver())
    app = create_app(runner_override=runner)

    # User A creates a pending draft task (executed directly until Phase 2 worker lands).
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    client = TestClient(app)
    created = runner.start_task(prompt="Draft email to Aarav", user_id="user-a")
    task_id = created["task_id"]
    assert created["status"] == "awaiting_approval"

    # User B cannot see, read, approve, or reject User A's task.
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-b", email="b@example.com")
    assert client.get("/tasks").json() == []
    assert client.get(f"/tasks/{task_id}").status_code == 404
    assert client.post(f"/tasks/{task_id}/approve", json={}).status_code == 404
    assert client.post(f"/tasks/{task_id}/reject", json={}).status_code == 404
    assert client.post(f"/tasks/{task_id}/cancel").status_code == 404
    assert client.post(f"/tasks/{task_id}/retry").status_code == 404


def test_login_and_signup_never_mutate_singleton_db_client(monkeypatch):
    """Regression test: supabase-py mutates a client's Authorization header on sign-in.

    Ensure /auth/login and /auth/signup always use create_auth_client(), never get_client().
    """
    import app.main as main_mod
    from types import SimpleNamespace

    auth_calls = []

    class FakeAuth:
        def sign_in_with_password(self, creds):
            auth_calls.append(("login", creds["email"]))
            return SimpleNamespace(
                user=SimpleNamespace(id="u-1", email=creds["email"]),
                session=SimpleNamespace(access_token="tok-1", refresh_token="ref-1"),
            )

        def sign_up(self, creds):
            auth_calls.append(("signup", creds["email"]))
            return SimpleNamespace(
                user=SimpleNamespace(id="u-2", email=creds["email"]),
                session=SimpleNamespace(access_token="tok-2", refresh_token="ref-2"),
            )

    def fake_create_auth_client():
        return SimpleNamespace(auth=FakeAuth())

    def forbid_singleton():
        raise AssertionError("Auth endpoints must not call singleton get_client()!")

    monkeypatch.setattr(main_mod, "create_auth_client", fake_create_auth_client)
    import app.db as db_mod
    monkeypatch.setattr(db_mod, "get_client", forbid_singleton)

    client, _ = _make_client([], monkeypatch, authenticated=False)
    r_login = client.post("/auth/login", json={"email": "a@example.com", "password": "password123"})
    assert r_login.status_code == 200
    assert r_login.json()["access_token"] == "tok-1"

    r_signup = client.post("/auth/signup", json={"email": "b@example.com", "password": "password123"})
    assert r_signup.status_code == 201
    assert r_signup.json()["access_token"] == "tok-2"

    assert auth_calls == [("login", "a@example.com"), ("signup", "b@example.com")]


def test_db_query_blocks_user_and_auth_tables():
    from app.tools import db_query

    for forbidden in ("tasks", "email_drafts", "public.tasks", "auth.users", "users"):
        res = db_query.execute_db_query(collection=forbidden)
        assert res["ok"] is False
        assert "Invalid table" in res["error"]


@pytest.mark.parametrize(
    "auth_exc",
    [
        AuthApiError("User already registered", 400, "user_already_exists"),
        AuthError("Database error saving new user", "unexpected_failure"),
    ],
)
def test_signup_sanitizes_internal_and_enumeration_auth_errors(monkeypatch, auth_exc):
    from types import SimpleNamespace
    import app.main as main_mod

    class FailingAuth:
        def sign_up(self, _creds):
            raise auth_exc

    monkeypatch.setattr(main_mod, "create_auth_client", lambda: SimpleNamespace(auth=FailingAuth()))
    client, _ = _make_client([], monkeypatch, authenticated=False)

    resp = client.post("/auth/signup", json={"email": "new@example.com", "password": "password123"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["detail"] == "Could not create account. Please check your details and try again."
    assert "already registered" not in body["detail"].lower()
    assert "database error" not in body["detail"].lower()
