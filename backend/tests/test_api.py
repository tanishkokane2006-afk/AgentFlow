from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.main import create_app


class InMemoryCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    def _key_field(self, filt: dict[str, Any]) -> str | None:
        for k in ("task_id", "draft_id", "email", "code"):
            if k in filt:
                return k
        return None

    def update_one(self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False):
        key_field = self._key_field(filt)
        if key_field is None:
            return
        key = filt[key_field]
        if key in self.docs:
            self.docs[key].update(update.get("$set", {}))
        elif upsert:
            doc = dict(update.get("$set", {}))
            self.docs[key] = doc

    def find_one(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        key_field = self._key_field(filt)
        if key_field is None:
            return None
        doc = self.docs.get(filt[key_field])
        if not doc:
            return None
        out = dict(doc)
        if projection and projection.get("_id") == 0:
            out.pop("_id", None)
        return out

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        rows = []
        for doc in self.docs.values():
            ok = True
            for k, v in filt.items():
                val = doc.get(k)
                if isinstance(v, dict) and "$in" in v:
                    if val not in v["$in"]:
                        ok = False
                elif val != v:
                    ok = False
            if ok:
                row = dict(doc)
                if projection and projection.get("_id") == 0:
                    row.pop("_id", None)
                rows.append(row)
        return InMemoryCursor(rows)


class InMemoryCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def sort(self, field: str, direction: int):
        self._rows.sort(key=lambda r: r.get(field, ""), reverse=(direction == -1))
        return self

    def limit(self, n: int):
        self._rows = self._rows[:n]
        return self

    def __iter__(self):
        return iter(self._rows)


class InMemoryDB:
    def __init__(self) -> None:
        self.cols = {
            "tasks": InMemoryCollection(),
            "email_drafts": InMemoryCollection(),
        }

    def __getitem__(self, name: str) -> InMemoryCollection:
        return self.cols[name]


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


def _make_client(scripted_responses: list[Any], monkeypatch) -> tuple[TestClient, InMemoryDB]:
    fake_db = InMemoryDB()
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    llm = MockLLM(scripted_responses)
    runner = TaskRunner(llm_factory=lambda _tools: llm)
    app = create_app(runner_override=runner)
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

    create_resp = client.post(
        "/tasks",
        json={"prompt": "Draft an email to Aarav about the Python role", "session_id": "sess_test"},
    )
    assert create_resp.status_code == 201
    task = create_resp.json()
    assert task["status"] == "awaiting_approval"
    assert task["pending_draft"] is not None
    assert task["pending_draft"]["status"] == "pending_approval"
    assert task["tool_calls"][0]["tool_name"] == "email_draft"
    assert task["tool_calls"][0]["status"] == "pending_approval"

    task_id = task["task_id"]

    # GET /tasks/{id} returns awaiting_approval state
    get_resp = client.get(f"/tasks/{task_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "awaiting_approval"

    # Approve the pending draft
    approve_resp = client.post(f"/tasks/{task_id}/approve", json={"note": "Looks good"})
    assert approve_resp.status_code == 200
    approved = approve_resp.json()
    assert approved["status"] == "completed"
    assert approved["pending_draft"]["status"] == "approved"
    assert approved["pending_draft"]["note"] == "Looks good"
    assert approved["tool_calls"][0]["status"] == "approved"
    assert "finalized" in approved["result"].lower()

    # Approving again should return 409 conflict
    again_resp = client.post(f"/tasks/{task_id}/approve", json={})
    assert again_resp.status_code == 409

    # Draft persisted in DB as approved
    draft_id = approved["pending_draft"]["draft_id"]
    assert fake_db["email_drafts"].docs[draft_id]["status"] == "approved"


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

    create_resp = client.post("/tasks", json={"prompt": "Draft a follow-up email to Meera"})
    assert create_resp.status_code == 201
    task = create_resp.json()
    assert task["status"] == "awaiting_approval"
    draft_id = task["pending_draft"]["draft_id"]

    reject_resp = client.post(
        f"/tasks/{task['task_id']}/reject",
        json={"note": "Tone needs editing"},
    )
    assert reject_resp.status_code == 200
    rejected = reject_resp.json()
    assert rejected["status"] == "rejected"
    assert rejected["pending_draft"] is None
    assert rejected["tool_calls"][0]["status"] == "rejected"
    assert "discarded" in rejected["result"].lower()
    assert "Tone needs editing" in rejected["result"]
    assert fake_db["email_drafts"].docs[draft_id]["status"] == "rejected"


def test_ollama_down_returns_clean_error(monkeypatch):
    scripted = [ConnectionError("connection refused")]
    client, _ = _make_client(scripted, monkeypatch)

    resp = client.post("/tasks", json={"prompt": "List open jobs"})
    assert resp.status_code == 201
    body = resp.json()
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

    # Mock health dependencies so test is fast & offline-safe
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "ping_mongo", lambda: (True, None))
    monkeypatch.setattr(main_mod, "check_ollama_health", lambda: (True, True, True, {"installed_models": ["qwen2.5:3b"]}))

    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"
