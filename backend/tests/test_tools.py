from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.tools import document_search, email_draft, mongo_query


class FakeCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = list(docs)

    def sort(self, spec):
        key, direction = spec[0]
        self._docs.sort(key=lambda d: d.get(key, 0), reverse=(direction == -1))
        return self

    def limit(self, n: int):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeCollection:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def find(self, filt: dict[str, Any], projection: dict[str, Any] | None = None):
        def matches(doc: dict[str, Any]) -> bool:
            for k, v in filt.items():
                val = doc.get(k)
                if isinstance(v, dict):
                    for op, target in v.items():
                        if op == "$gt" and not (val is not None and val > target):
                            return False
                        if op == "$gte" and not (val is not None and val >= target):
                            return False
                        if op == "$lt" and not (val is not None and val < target):
                            return False
                        if op == "$in":
                            if isinstance(val, list):
                                if not any(item in target for item in val):
                                    return False
                            elif val not in target:
                                return False
                        if op == "$eq" and val != target:
                            return False
                else:
                    if val != v:
                        return False
            return True

        rows = []
        for d in self._docs:
            if matches(d):
                row = dict(d)
                if projection and projection.get("_id") == 0:
                    row.pop("_id", None)
                rows.append(row)
        return FakeCursor(rows)


class FakeDB:
    def __init__(self, collections: dict[str, list[dict[str, Any]]]) -> None:
        self._collections = {k: FakeCollection(v) for k, v in collections.items()}

    def __getitem__(self, name: str) -> FakeCollection:
        return self._collections[name]


@pytest.fixture(autouse=True)
def reset_tool_providers():
    yield
    mongo_query.reset_db_provider()
    document_search.reset_document_search_deps()


# ---------- mongo_query tests ----------


def test_mongo_query_filters_and_sorts_candidates():
    fake_db = FakeDB(
        {
            "candidates": [
                {"_id": "1", "name": "Alice", "email": "alice@example.com", "skills": ["Python", "SQL"], "cgpa": 8.8},
                {"_id": "2", "name": "Bob", "email": "bob@example.com", "skills": ["Java"], "cgpa": 9.0},
                {"_id": "3", "name": "Cara", "email": "cara@example.com", "skills": ["Python"], "cgpa": 7.1},
                {"_id": "4", "name": "Dan", "email": "dan@example.com", "skills": ["Python", "FastAPI"], "cgpa": 9.1},
            ],
            "job_postings": [],
        }
    )
    mongo_query.set_db_provider(lambda: fake_db)

    res = mongo_query.execute_mongo_query(
        collection="candidates",
        filters={"skills": {"$in": ["Python"]}, "cgpa": {"$gt": 7.5}},
        limit=10,
        sort_by="cgpa",
        sort_order="desc",
    )
    assert res["ok"] is True
    assert res["count"] == 2
    assert [r["name"] for r in res["results"]] == ["Dan", "Alice"]
    assert "_id" not in res["results"][0]


def test_mongo_query_caps_limit():
    fake_db = FakeDB(
        {
            "candidates": [
                {"name": f"Cand{i}", "email": f"c{i}@example.com", "skills": ["Python"], "cgpa": 8.0}
                for i in range(40)
            ],
            "job_postings": [],
        }
    )
    mongo_query.set_db_provider(lambda: fake_db)

    res = mongo_query.execute_mongo_query(collection="candidates", limit=100)
    assert res["ok"] is True
    assert res["limit"] == mongo_query.MAX_QUERY_LIMIT
    assert res["count"] == mongo_query.MAX_QUERY_LIMIT


def test_mongo_query_accepts_null_sort_order_from_llm():
    fake_db = FakeDB(
        {
            "candidates": [
                {"name": "Alice", "email": "alice@example.com", "skills": ["Python"], "cgpa": 8.8}
            ],
            "job_postings": [],
        }
    )
    mongo_query.set_db_provider(lambda: fake_db)
    raw = mongo_query.mongo_query_tool.invoke(
        {"collection": "candidates", "filters": {"cgpa": {"$gt": 7.5}}, "sort_by": None, "sort_order": None}
    )
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["count"] == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"collection": "tasks"},  # disallowed collection
        {"collection": "users"},  # unknown collection
        {"collection": "candidates", "filters": {"$where": "this.cgpa > 8"}},  # top-level $where
        {"collection": "candidates", "filters": {"cgpa": {"$function": "x"}}},  # disallowed operator
        {"collection": "candidates", "filters": {"password": "abc"}},  # disallowed field
        {"collection": "candidates", "filters": {"name": {"$options": "i"}}},  # $options without $regex
        {"collection": "candidates", "filters": {"name": {"$regex": "(a+)+"}}},  # unsafe regex
        {"collection": "candidates", "sort_by": "nonexistent"},  # disallowed sort_by
        {"collection": "candidates", "sort_order": "sideways"},  # invalid sort_order
        {"collection": "candidates", "limit": 0},  # limit < 1
    ],
)
def test_mongo_query_rejects_unsafe_inputs(kwargs):
    res = mongo_query.execute_mongo_query(**kwargs)
    assert res["ok"] is False
    assert "error" in res


def test_mongo_query_tool_returns_json():
    fake_db = FakeDB({"candidates": [], "job_postings": [{"code": "JOB-1", "title": "Dev", "status": "open"}]})
    mongo_query.set_db_provider(lambda: fake_db)
    raw = mongo_query.mongo_query_tool.invoke({"collection": "job_postings", "filters": {"status": "open"}})
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["count"] == 1


# ---------- document_search tests ----------


def _fake_embed(text: str) -> list[float]:
    t = text.lower()
    return [
        float("cgpa" in t or "eligibility" in t or "hiring" in t),
        float("interview" in t or "round" in t or "feedback" in t),
        float("email" in t or "draft" in t or "approve" in t),
        float("remote" in t or "intern" in t),
    ]


def test_document_search_ranks_semantic_matches(tmp_path: Path):
    store_path = tmp_path / "vs.json"
    store = document_search.LocalVectorStore(store_path)
    docs = [
        {"id": "d1", "title": "Eligibility", "category": "policy", "content": "Minimum CGPA for hiring is 7.5."},
        {"id": "d2", "title": "Interviews", "category": "policy", "content": "Three interview rounds with feedback."},
        {"id": "d3", "title": "Email Policy", "category": "policy", "content": "Every email must stay a draft until approved."},
    ]
    count = store.build_and_save(docs, embed_fn=_fake_embed, model_name="fake-embed")
    assert count == 3

    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=store_path)
    res = document_search.execute_document_search(query="minimum cgpa eligibility", top_k=2)
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["results"][0]["id"] == "d1"
    assert res["results"][0]["score"] > res["results"][1]["score"]


def test_document_search_validation_and_missing_store(tmp_path: Path):
    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=tmp_path / "missing.json")
    assert document_search.execute_document_search(query="a")["ok"] is False
    assert document_search.execute_document_search(query="policy", top_k=0)["ok"] is False
    missing_res = document_search.execute_document_search(query="hiring policy", top_k=2)
    assert missing_res["ok"] is False
    assert "seed_data.py" in missing_res["error"]


def test_cosine_similarity_edge_cases():
    assert document_search.cosine_similarity([], []) == 0.0
    assert document_search.cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0
    assert document_search.cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert document_search.cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


# ---------- email_draft tests ----------


def test_email_draft_creates_pending_draft_only():
    res = email_draft.build_email_draft(
        recipients=["Aarav.Demo@example.com", "aarav.demo@example.com", "meera@example.com"],
        subject="Interview Invitation",
        body="Hello, we would like to invite you to the technical interview round.",
        task_id="task_123",
    )
    assert res["ok"] is True
    draft = res["draft"]
    assert draft["status"] == "pending_approval"
    assert draft["recipients"] == ["aarav.demo@example.com", "meera@example.com"]
    assert draft["task_id"] == "task_123"
    assert "No email was sent" in res["message"]


@pytest.mark.parametrize(
    "recipients,subject,body",
    [
        ([], "Valid Subject", "Valid body content here."),
        (["not-an-email"], "Valid Subject", "Valid body content here."),
        (["ok@example.com"], "Hi", "Valid body content here."),
        (["ok@example.com"], "Valid Subject", "Short"),
    ],
)
def test_email_draft_validation_errors(recipients, subject, body):
    res = email_draft.build_email_draft(recipients=recipients, subject=subject, body=body)
    assert res["ok"] is False
    assert res["draft"] is None
