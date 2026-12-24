from __future__ import annotations

import json
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from app.agent import runner as runner_mod
from app.agent.graph import _format_tool_error, build_agent_graph
from app.agent.router import classify_intent
from app.agent.runner import TaskRunner
from app.tools import mongo_query
from app.tools.mongo_query import MongoQueryInput
from pydantic import ValidationError


class SimpleFakeCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = list(docs)

    def sort(self, *args):
        return self

    def limit(self, n: int):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class SimpleFakeCollection:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        rows = []
        for doc in self._docs:
            ok = True
            for k, v in filt.items():
                val = doc.get(k)
                if isinstance(v, dict):
                    if "$eq" in v and val != v["$eq"]:
                        ok = False
                elif val != v:
                    ok = False
            if ok:
                row = dict(doc)
                if projection and projection.get("_id") == 0:
                    row.pop("_id", None)
                rows.append(row)
        return SimpleFakeCursor(rows)


class SimpleFakeDB:
    def __init__(self, collections: dict[str, list[dict[str, Any]]]) -> None:
        self._cols = {k: SimpleFakeCollection(v) for k, v in collections.items()}

    def __getitem__(self, name: str):
        return self._cols[name]


class MockTaskCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    def update_one(self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False):
        key_field = "task_id" if "task_id" in filt else "draft_id"
        key = filt[key_field]
        if key in self.docs:
            self.docs[key].update(update.get("$set", {}))
        elif upsert:
            self.docs[key] = dict(update.get("$set", {}))

    def find_one(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        key_field = "task_id" if "task_id" in filt else "draft_id"
        return self.docs.get(filt[key_field])

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        return SimpleFakeCursor([])


class MockRunnerDB:
    def __init__(self) -> None:
        self._cols = {"tasks": MockTaskCollection(), "email_drafts": MockTaskCollection()}

    def __getitem__(self, name: str):
        return self._cols[name]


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
def _reset_mongo_provider():
    yield
    mongo_query.reset_db_provider()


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
            ("mongo_query", "email_draft"),
            (),
        ),
        (
            "List all open job postings.",
            "lookup",
            ("mongo_query",),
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


def test_mongo_query_enum_and_semantic_feedback():
    # Bad employment_type casing
    res_emp = mongo_query.execute_mongo_query(
        collection="job_postings",
        filters={"employment_type": "full_time"},
    )
    assert res_emp["ok"] is False
    assert "Full-time" in res_emp["error"]
    assert "Internship" in res_emp["error"]

    # Bad job status enum
    res_status = mongo_query.execute_mongo_query(
        collection="job_postings",
        filters={"status": "active"},
    )
    assert res_status["ok"] is False
    assert "'open'" in res_status["error"]
    assert "'closed'" in res_status["error"]

    # Email address passed inside 'name' field
    res_name_email = mongo_query.execute_mongo_query(
        collection="candidates",
        filters={"name": {"$eq": "aarav.demo@example.com"}},
    )
    assert res_name_email["ok"] is False
    assert "email" in res_name_email["error"].lower()

    # Cross-collection field hint (title on candidates)
    res_cross = mongo_query.execute_mongo_query(
        collection="candidates",
        filters={"title": "Python Dev"},
    )
    assert res_cross["ok"] is False
    assert "job_postings" in res_cross["error"]

    # Operator name mistakenly passed as raw scalar value
    res_raw_op = mongo_query.execute_mongo_query(
        collection="candidates",
        filters={"skills": "$eq"},
    )
    assert res_raw_op["ok"] is False
    assert "operator name" in res_raw_op["error"]


def test_mongo_query_accepts_null_limit_and_emits_empty_hint():
    fake_db = SimpleFakeDB({"candidates": [{"name": "Aarav Demo", "email": "aarav@example.com"}], "job_postings": []})
    mongo_query.set_db_provider(lambda: fake_db)

    ok_res = mongo_query.execute_mongo_query(collection="candidates", filters=None, limit=None)
    assert ok_res["ok"] is True
    assert ok_res["limit"] == mongo_query.DEFAULT_QUERY_LIMIT
    assert ok_res["count"] == 1

    empty_res = mongo_query.execute_mongo_query(collection="candidates", filters={"name": "Nobody"})
    assert empty_res["ok"] is True
    assert empty_res["count"] == 0
    assert "hint" in empty_res
    assert "email" in empty_res["hint"]
    assert "CSE" in empty_res["hint"]


def test_format_tool_error_strips_pydantic_urls():
    with pytest.raises(ValidationError) as exc_info:
        MongoQueryInput.model_validate({"filters": {"status": "open"}})
    msg = _format_tool_error("mongo_query", exc_info.value)
    assert "collection" in msg
    assert "Allowed collections" in msg
    assert "errors.pydantic.dev" not in msg


# ---------- Graph router nudge & empty-result retry tests ----------


def test_router_nudges_model_to_call_email_draft_when_skipped(monkeypatch):
    fake_db = MockRunnerDB()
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


def test_graph_retries_once_on_empty_mongo_query():
    fake_db = SimpleFakeDB(
        {
            "candidates": [{"name": "Aarav Demo", "email": "aarav.demo@example.com"}],
            "job_postings": [],
        }
    )
    mongo_query.set_db_provider(lambda: fake_db)
    llm = ScriptedLLM(
        [
            AIMessage(content="1. Find candidate"),  # plan
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "mongo_query",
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
                        "name": "mongo_query",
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
