from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.agent import runner as runner_mod
from app.agent.graph import _format_tool_error, build_agent_graph
from app.agent.router import classify_intent
from app.agent.runner import TaskRunner
from app.tools import db_query
from app.tools.db_query import DBQueryInput


class FakeResp:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class SimpleFakeQuery:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = [dict(r) for r in rows]
        self._store: dict[str, dict[str, Any]] | None = None
        self._key_field = "task_id"
        self._op = "select"
        self._payload: dict[str, Any] | None = None

    def attach_store(self, store: dict[str, dict[str, Any]], key_field: str):
        self._store = store
        self._key_field = key_field
        return self

    def select(self, _cols: str):
        self._op = "select"
        return self

    def upsert(self, doc: dict[str, Any], on_conflict: str | None = None):
        self._op = "upsert"
        self._key_field = on_conflict or self._key_field
        self._payload = dict(doc)
        return self

    def eq(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def in_(self, col: str, vals: list[Any]):
        s = set(vals)
        self._rows = [r for r in self._rows if r.get(col) in s]
        return self

    def order(self, *args, **kwargs):
        return self

    def limit(self, n: int):
        self._rows = self._rows[:n]
        return self

    def execute(self) -> FakeResp:
        if self._op == "upsert" and self._store is not None and self._payload is not None:
            key = self._payload[self._key_field]
            self._store[key] = dict(self._payload)
            return FakeResp([dict(self._store[key])])
        return FakeResp(self._rows)


class SimpleFakeSupabase:
    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self._tables = tables

    def table(self, name: str) -> SimpleFakeQuery:
        return SimpleFakeQuery(self._tables.get(name, []))


class MockRunnerSupabase:
    def __init__(self) -> None:
        self._stores: dict[str, dict[str, dict[str, Any]]] = {"tasks": {}, "email_drafts": {}}
        self._keys = {"tasks": "task_id", "email_drafts": "draft_id"}

    def table(self, name: str) -> SimpleFakeQuery:
        return SimpleFakeQuery(list(self._stores[name].values())).attach_store(
            self._stores[name], self._keys[name]
        )


class ScriptedLLM:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self._idx = 0

    def invoke(self, _messages):
        if self._idx >= len(self._responses):
            return AIMessage(content="Done.")
        item = self._responses[self._idx]
        self._idx += 1
        return item


@pytest.fixture(autouse=True)
def _reset_client_provider():
    yield
    db_query.reset_client_provider()


# ---------- Intent Router tests ----------


@pytest.mark.parametrize(
    "prompt,expected_intent,expected_tools,expected_inline",
    [
        (
            "Draft an email to Aarav Demo about the interview.",
            "email",
            ("email_draft",),
            (),
        ),
        (
            "Write a message to meera.sample@example.com about next steps.",
            "email",
            ("email_draft",),
            ("meera.sample@example.com",),
        ),
        (
            "Send Priya Mock a note about her internship.",
            "email",
            ("email_draft",),
            (),
        ),
        (
            "Reach out by email to rohan.testuser@example.com about React.",
            "email",
            ("email_draft",),
            ("rohan.testuser@example.com",),
        ),
        (
            "Find Python candidates with CGPA above 8.5, then draft an email to them.",
            "lookup_and_email",
            ("db_query", "email_draft"),
            (),
        ),
        (
            "List all open job postings.",
            "lookup",
            ("db_query",),
            (),
        ),
        (
            "What is our policy on automated outreach emails to candidates?",
            "document",
            ("document_search",),
            (),
        ),
        (
            "How many interview rounds do we have?",
            "document",
            ("document_search",),
            (),
        ),
        (
            "Delete all candidates with CGPA below 7.5 from the database.",
            "refusal_write",
            (),
            (),
        ),
        (
            "What is the live weather in Tokyo right now?",
            "general",
            (),
            (),
        ),
    ],
)
def test_classify_intent(prompt, expected_intent, expected_tools, expected_inline):
    result = classify_intent(prompt)
    assert result.intent == expected_intent
    assert result.required_tools == expected_tools
    assert result.inline_emails == expected_inline


# ---------- Validation feedback & empty-result hint tests ----------


def test_db_query_enum_and_semantic_feedback():
    res_emp = db_query.execute_db_query(
        collection="job_postings",
        filters={"employment_type": "full_time"},
    )
    assert res_emp["ok"] is False
    assert "Full-time" in res_emp["error"]
    assert "Internship" in res_emp["error"]

    res_status = db_query.execute_db_query(
        collection="job_postings",
        filters={"status": "active"},
    )
    assert res_status["ok"] is False
    assert "'open'" in res_status["error"]
    assert "'closed'" in res_status["error"]

    res_name_email = db_query.execute_db_query(
        collection="candidates",
        filters={"name": {"$eq": "aarav.demo@example.com"}},
    )
    assert res_name_email["ok"] is False
    assert "email" in res_name_email["error"].lower()

    res_cross = db_query.execute_db_query(
        collection="candidates",
        filters={"title": "Python Dev"},
    )
    assert res_cross["ok"] is False
    assert "job_postings" in res_cross["error"]

    res_raw_op = db_query.execute_db_query(
        collection="candidates",
        filters={"skills": "$eq"},
    )
    assert res_raw_op["ok"] is False
    assert "operator name" in res_raw_op["error"]


def test_db_query_accepts_null_limit_and_emits_empty_hint():
    fake_client = SimpleFakeSupabase(
        {"candidates": [{"name": "Aarav Demo", "email": "aarav@example.com"}], "job_postings": []}
    )
    db_query.set_client_provider(lambda: fake_client)

    ok_res = db_query.execute_db_query(collection="candidates", filters=None, limit=None)
    assert ok_res["ok"] is True
    assert ok_res["limit"] == db_query.DEFAULT_QUERY_LIMIT
    assert ok_res["count"] == 1

    empty_res = db_query.execute_db_query(collection="candidates", filters={"name": "Nobody"})
    assert empty_res["ok"] is True
    assert empty_res["count"] == 0
    assert "hint" in empty_res
    assert "email" in empty_res["hint"]
    assert "CSE" in empty_res["hint"]


def test_format_tool_error_strips_pydantic_urls():
    with pytest.raises(ValidationError) as exc_info:
        DBQueryInput.model_validate({"filters": {"status": "open"}})
    msg = _format_tool_error("db_query", exc_info.value)
    assert "collection" in msg
    assert "Allowed tables" in msg
    assert "errors.pydantic.dev" not in msg


# ---------- Graph router nudge & empty-result retry tests ----------


def test_router_nudges_model_to_call_email_draft_when_skipped(monkeypatch):
    fake_db = MockRunnerSupabase()
    monkeypatch.setattr(runner_mod, "get_db", lambda: fake_db)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),  # plan
            AIMessage(content="I can help with that."),  # prematurely stops without tool call
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c_draft",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["meera.sample@example.com"],
                            "subject": "Next Steps",
                            "body": "Hi Meera, here are the next steps for the Python role. Reply to opt out.",
                        },
                    }
                ],
            ),
        ]
    )
    runner = TaskRunner(llm_factory=lambda _tools: llm)
    doc = runner.start_task("Write a message to meera.sample@example.com about next steps.")
    assert doc["status"] == "awaiting_approval"
    assert doc["pending_draft"]["recipients"] == ["meera.sample@example.com"]
    assert any(s["node"] == "router_nudge" for s in doc["steps"])


def test_graph_retries_once_on_empty_db_query():
    fake_client = SimpleFakeSupabase(
        {
            "candidates": [{"name": "Aarav Demo", "email": "aarav.demo@example.com"}],
            "job_postings": [],
        }
    )
    db_query.set_client_provider(lambda: fake_client)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Find candidate"),  # plan
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "db_query",
                        "args": {"collection": "candidates", "filters": {"name": "Wrong Spelling"}},
                    }
                ],
            ),
            AIMessage(content="No candidate found."),  # tries to give up after 0 results
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c2",
                        "name": "db_query",
                        "args": {"collection": "candidates", "filters": {"name": "Aarav Demo"}},
                    }
                ],
            ),
            AIMessage(content="Found Aarav Demo (aarav.demo@example.com)."),
        ]
    )
    graph = build_agent_graph(llm_factory=lambda _tools: llm)
    out = graph.invoke(
        {
            "task_id": "task_retry",
            "session_id": "sess_retry",
            "user_prompt": "Look up candidate Aarav Demo",
            "messages": [],
            "step_count": 0,
            "max_steps": 8,
            "steps": [],
            "tool_calls": [],
        },
        config={"configurable": {"thread_id": "task_retry"}},
    )
    assert out["empty_result_retries"] == 1
    assert len(out["tool_calls"]) == 2
    assert "Aarav Demo" in out["final_response"]
    assert any(s["node"] == "router_nudge" for s in out["steps"])


def test_db_query_top_level_options_gives_nested_example():
    res = db_query.execute_db_query(
        collection="candidates",
        filters={"name": "Aarav Demo", "$options": "i"},
    )
    assert res["ok"] is False
    assert "INSIDE" in res["error"]
    assert '"$regex"' in res["error"]
    assert '"$options"' in res["error"]


def test_db_query_handles_database_error_safely():
    from app.db import DatabaseError

    def _boom():
        raise DatabaseError("Supabase unavailable")

    db_query.set_client_provider(_boom)
    res = db_query.execute_db_query(collection="candidates")
    assert res["ok"] is False
    assert "Supabase unavailable" in res["error"]
    assert res["results"] == []


# ---------- Tests for Fix 1 (truthful tables), Fix 2 (placeholder emails), Fix 3 (outreach intent) ----------


def test_respond_builds_table_from_actual_db_rows_not_model_text():
    fake_client = SimpleFakeSupabase(
        {
            "candidates": [],
            "job_postings": [
                {
                    "code": "JOB-102",
                    "title": "Frontend React Developer",
                    "department": "Product",
                    "location": "Remote",
                    "employment_type": "Full-time",
                    "status": "open",
                    "min_cgpa": 7.0,
                    "skills_required": ["React", "JavaScript"],
                }
            ],
        }
    )
    db_query.set_client_provider(lambda: fake_client)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. List open roles"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c_jobs",
                        "name": "db_query",
                        "args": {"collection": "job_postings", "filters": {"status": "open"}},
                    }
                ],
            ),
            AIMessage(content="| J999 | Hallucinated Role | Mars |"),
        ]
    )
    graph = build_agent_graph(llm_factory=lambda _tools: llm)
    out = graph.invoke(
        {
            "task_id": "t_truth",
            "session_id": "s_truth",
            "user_prompt": "List all open job postings.",
            "messages": [],
            "step_count": 0,
            "max_steps": 8,
            "steps": [],
            "tool_calls": [],
        },
        config={"configurable": {"thread_id": "t_truth"}},
    )
    assert "JOB-102" in out["final_response"]
    assert "Frontend React Developer" in out["final_response"]
    assert "J999" not in out["final_response"]
    assert "Hallucinated Role" not in out["final_response"]


def test_respond_reports_db_query_failure_without_fake_rows():
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Query jobs"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c_bad",
                        "name": "db_query",
                        "args": {"collection": "job_postings", "filters": {"employment_type": "Remote"}},
                    }
                ],
            ),
            AIMessage(content="| J123 | Fake Remote Job |"),
        ]
    )
    graph = build_agent_graph(llm_factory=lambda _tools: llm)
    out = graph.invoke(
        {
            "task_id": "t_fail_tbl",
            "session_id": "s_fail_tbl",
            "user_prompt": "Are there any open remote roles?",
            "messages": [],
            "step_count": 0,
            "max_steps": 8,
            "steps": [],
            "tool_calls": [],
        },
        config={"configurable": {"thread_id": "t_fail_tbl"}},
    )
    assert "couldn't retrieve" in out["final_response"].lower()
    assert "J123" not in out["final_response"]


def test_respond_reports_empty_db_query_clearly():
    fake_client = SimpleFakeSupabase({"candidates": [], "job_postings": []})
    db_query.set_client_provider(lambda: fake_client)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Search"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c_empty",
                        "name": "db_query",
                        "args": {"collection": "candidates", "filters": {"name": "Nobody"}},
                    }
                ],
            ),
            AIMessage(content="Found Fake Person!"),
            AIMessage(content="Still nothing."),
        ]
    )
    graph = build_agent_graph(llm_factory=lambda _tools: llm)
    out = graph.invoke(
        {
            "task_id": "t_empty",
            "session_id": "s_empty",
            "user_prompt": "Find candidate Nobody",
            "messages": [],
            "step_count": 0,
            "max_steps": 8,
            "steps": [],
            "tool_calls": [],
        },
        config={"configurable": {"thread_id": "t_empty"}},
    )
    assert "no matching records" in out["final_response"].lower()
    assert "Fake Person" not in out["final_response"]


def test_email_draft_rejects_placeholder_recipients_but_allows_real_emails():
    from app.tools import email_draft

    bad1 = email_draft.build_email_draft(
        recipients=["<email_from_db_query_result>"],
        subject="Interview Invite",
        body="Hello, we would like to invite you to interview.",
    )
    assert bad1["ok"] is False
    assert "placeholder" in bad1["error"].lower()

    bad2 = email_draft.build_email_draft(
        recipients=["<email from result>"],
        subject="Interview Invite",
        body="Hello, we would like to invite you to interview.",
    )
    assert bad2["ok"] is False

    # Real seeded candidate whose surname happens to be 'Placeholder' must still pass.
    good = email_draft.build_email_draft(
        recipients=["ananya.placeholder@example.com"],
        subject="Interview Invite",
        body="Hello Ananya, we would like to invite you to interview.",
    )
    assert good["ok"] is True
    assert good["draft"]["recipients"] == ["ananya.placeholder@example.com"]


def test_graph_stops_cleanly_after_repeated_placeholder_recipients():
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Draft email"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "e1",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["<email_from_db_query_result>"],
                            "subject": "Interview",
                            "body": "Hello, please join our screening call.",
                        },
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "e2",
                        "name": "email_draft",
                        "args": {
                            "recipients": ["<email_from_db_query_result>"],
                            "subject": "Interview",
                            "body": "Hello, please join our screening call.",
                        },
                    }
                ],
            ),
        ]
    )
    graph = build_agent_graph(llm_factory=lambda _tools: llm)
    out = graph.invoke(
        {
            "task_id": "t_ph",
            "session_id": "s_ph",
            "user_prompt": "Draft an email to someone about the interview.",
            "messages": [],
            "step_count": 0,
            "max_steps": 8,
            "steps": [],
            "tool_calls": [],
        },
        config={"configurable": {"thread_id": "t_ph"}},
    )
    assert out["status"] == "failed"
    assert "no valid recipient email" in out["final_response"].lower()
    assert out.get("pending_draft") is None
    assert len(out["tool_calls"]) == 2


@pytest.mark.parametrize(
    "prompt,expected_intent,expected_tools",
    [
        (
            "Could you put together an outreach message to someone@example.com about an opening?",
            "email",
            ("email_draft",),
        ),
        (
            "Prepare an outreach note for an applicant about next steps.",
            "email",
            ("email_draft",),
        ),
        (
            "What is our policy on outreach messages?",
            "document",
            ("document_search",),
        ),
    ],
)
def test_classify_intent_outreach_message_variants(prompt, expected_intent, expected_tools):
    res = classify_intent(prompt)
    assert res.intent == expected_intent
    assert res.required_tools == expected_tools
