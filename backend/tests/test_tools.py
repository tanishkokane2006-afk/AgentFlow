from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from app.tools import db_query, document_search, email_draft


class FakeResponse:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data


class FakeTableQuery:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = [dict(r) for r in rows]
        self._select_cols: list[str] | None = None
        self._order_col: str | None = None
        self._order_desc: bool = False
        self._limit_val: int | None = None

    def select(self, cols: str):
        if cols != "*":
            self._select_cols = [c.strip() for c in cols.split(",") if c.strip()]
        return self

    def eq(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) == val]
        return self

    def neq(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) != val]
        return self

    def gt(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) > val]
        return self

    def gte(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) >= val]
        return self

    def lt(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) < val]
        return self

    def lte(self, col: str, val: Any):
        self._rows = [r for r in self._rows if r.get(col) is not None and r.get(col) <= val]
        return self

    def in_(self, col: str, vals: list[Any]):
        s = set(vals)
        self._rows = [r for r in self._rows if r.get(col) in s]
        return self

    def overlaps(self, col: str, vals: list[Any]):
        s = set(vals)
        self._rows = [r for r in self._rows if isinstance(r.get(col), list) and any(x in s for x in r[col])]
        return self

    def contains(self, col: str, vals: list[Any]):
        self._rows = [
            r for r in self._rows if isinstance(r.get(col), list) and all(x in r[col] for x in vals)
        ]
        return self

    def ilike(self, col: str, pattern: str):
        regex = "^" + re.escape(pattern).replace("%", ".*") + "$"
        self._rows = [r for r in self._rows if re.search(regex, str(r.get(col) or ""), re.IGNORECASE)]
        return self

    def like(self, col: str, pattern: str):
        regex = "^" + re.escape(pattern).replace("%", ".*") + "$"
        self._rows = [r for r in self._rows if re.search(regex, str(r.get(col) or ""))]
        return self

    def order(self, col: str, desc: bool = False):
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, n: int):
        self._limit_val = n
        return self

    def execute(self) -> FakeResponse:
        rows = list(self._rows)
        if self._order_col is not None:
            rows.sort(key=lambda r: r.get(self._order_col, 0), reverse=self._order_desc)
        if self._limit_val is not None:
            rows = rows[: self._limit_val]
        if self._select_cols is not None:
            rows = [{k: r.get(k) for k in self._select_cols if k in r} for r in rows]
        return FakeResponse(rows)


class FakeSupabaseClient:
    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self._tables = tables

    def table(self, name: str) -> FakeTableQuery:
        return FakeTableQuery(self._tables.get(name, []))


@pytest.fixture(autouse=True)
def reset_tool_providers():
    yield
    db_query.reset_client_provider()
    document_search.reset_document_search_deps()


# ---------- db_query tests ----------


def test_db_query_filters_and_sorts_candidates():
    fake_client = FakeSupabaseClient(
        {
            "candidates": [
                {"id": 1, "name": "Alice", "email": "alice@example.com", "skills": ["Python", "SQL"], "cgpa": 8.8},
                {"id": 2, "name": "Bob", "email": "bob@example.com", "skills": ["Java"], "cgpa": 9.0},
                {"id": 3, "name": "Cara", "email": "cara@example.com", "skills": ["Python"], "cgpa": 7.1},
                {"id": 4, "name": "Dan", "email": "dan@example.com", "skills": ["Python", "FastAPI"], "cgpa": 9.1},
            ],
            "job_postings": [],
        }
    )
    db_query.set_client_provider(lambda: fake_client)

    res = db_query.execute_db_query(
        collection="candidates",
        filters={"skills": {"$in": ["Python"]}, "cgpa": {"$gt": 7.5}},
        limit=10,
        sort_by="cgpa",
        sort_order="desc",
    )
    assert res["ok"] is True
    assert res["count"] == 2
    assert [r["name"] for r in res["results"]] == ["Dan", "Alice"]
    assert "id" not in res["results"][0]


def test_db_query_caps_limit():
    fake_client = FakeSupabaseClient(
        {
            "candidates": [
                {"name": f"Cand{i}", "email": f"c{i}@example.com", "skills": ["Python"], "cgpa": 8.0}
                for i in range(40)
            ],
            "job_postings": [],
        }
    )
    db_query.set_client_provider(lambda: fake_client)

    res = db_query.execute_db_query(collection="candidates", limit=100)
    assert res["ok"] is True
    assert res["limit"] == db_query.MAX_QUERY_LIMIT
    assert res["count"] == db_query.MAX_QUERY_LIMIT


def test_db_query_accepts_null_sort_order_from_llm():
    fake_client = FakeSupabaseClient(
        {
            "candidates": [
                {"name": "Alice", "email": "alice@example.com", "skills": ["Python"], "cgpa": 8.8}
            ],
            "job_postings": [],
        }
    )
    db_query.set_client_provider(lambda: fake_client)
    raw = db_query.db_query_tool.invoke(
        {"collection": "candidates", "filters": {"cgpa": {"$gt": 7.5}}, "sort_by": None, "sort_order": None}
    )
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["count"] == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"collection": "tasks"},  # disallowed table
        {"collection": "users"},  # unknown table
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
def test_db_query_rejects_unsafe_inputs(kwargs):
    res = db_query.execute_db_query(**kwargs)
    assert res["ok"] is False
    assert "error" in res


def test_db_query_tool_returns_json():
    fake_client = FakeSupabaseClient(
        {"candidates": [], "job_postings": [{"code": "JOB-1", "title": "Dev", "status": "open"}]}
    )
    db_query.set_client_provider(lambda: fake_client)
    raw = db_query.db_query_tool.invoke({"collection": "job_postings", "filters": {"status": "open"}})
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
    count = store.build_and_save(docs, embed_fn=_fake_embed, model_name="nomic-embed-text")
    assert count == 3

    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=store_path)
    res = document_search.execute_document_search(query="minimum cgpa eligibility", top_k=2)
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["results"][0]["id"] == "d1"
    assert res["results"][0]["score"] > res["results"][1]["score"]


def test_document_search_model_mismatch_and_missing_metadata(tmp_path: Path):
    import json as json_mod

    store_path = tmp_path / "vs_mismatch.json"
    store = document_search.LocalVectorStore(store_path)
    docs = [{"id": "d1", "title": "Policy", "category": "policy", "content": "Minimum CGPA 7.5."}]
    store.build_and_save(docs, embed_fn=_fake_embed, model_name="other-embed-model")

    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=store_path)
    mismatch = document_search.execute_document_search(query="cgpa policy", top_k=1)
    assert mismatch["ok"] is False
    assert "mismatch" in mismatch["error"].lower()
    assert "seed_data.py" in mismatch["error"]

    # Backward compatibility: legacy store without embedding_model metadata still works.
    legacy_path = tmp_path / "vs_legacy.json"
    legacy_path.write_text(
        json_mod.dumps({"documents": [{**docs[0], "embedding": _fake_embed("cgpa policy")}]}),
        encoding="utf-8",
    )
    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=legacy_path)
    legacy_res = document_search.execute_document_search(query="cgpa policy", top_k=1)
    assert legacy_res["ok"] is True
    assert legacy_res["results"][0]["id"] == "d1"


def test_document_search_dimension_mismatch_and_non_finite_vectors(tmp_path: Path):
    import json as json_mod

    store_path = tmp_path / "vs_dim.json"
    store = document_search.LocalVectorStore(store_path)
    docs = [{"id": "d1", "title": "Policy", "category": "policy", "content": "CGPA."}]
    store.build_and_save(docs, embed_fn=lambda _t: [1.0, 0.0, 0.0], model_name="nomic-embed-text")

    document_search.set_document_search_deps(embed_fn=lambda _t: [1.0, 0.0], store_path=store_path)
    dim_res = document_search.execute_document_search(query="cgpa", top_k=1)
    assert dim_res["ok"] is False
    assert "dimension mismatch" in dim_res["error"].lower()

    # Reject NaN and Infinity in query and stored embeddings.
    document_search.set_document_search_deps(embed_fn=lambda _t: [float("nan"), 0.0, 0.0], store_path=store_path)
    nan_res = document_search.execute_document_search(query="cgpa", top_k=1)
    assert nan_res["ok"] is False
    assert "non-finite" in nan_res["error"].lower()

    inf_path = tmp_path / "vs_inf.json"
    inf_path.write_text(
        json_mod.dumps({"embedding_model": "nomic-embed-text", "documents": [{**docs[0], "embedding": [1.0, float("inf")]}]}),
        encoding="utf-8",
    )
    document_search.set_document_search_deps(embed_fn=lambda _t: [1.0, 0.0], store_path=inf_path)
    inf_res = document_search.execute_document_search(query="cgpa", top_k=1)
    assert inf_res["ok"] is False
    assert "non-finite" in inf_res["error"].lower()


def test_document_search_validation_and_missing_store(tmp_path: Path):
    document_search.set_document_search_deps(embed_fn=_fake_embed, store_path=tmp_path / "missing.json")
    assert document_search.execute_document_search(query="a")["ok"] is False
    assert document_search.execute_document_search(query="policy", top_k=0)["ok"] is False
    missing_res = document_search.execute_document_search(query="hiring policy", top_k=2)
    assert missing_res["ok"] is False
    assert "seed_data.py" in missing_res["error"]


def test_seed_data_vectors_only_and_flag_validation(monkeypatch):
    import importlib.util
    import sys

    seed_path = Path(__file__).resolve().parents[1] / "scripts" / "seed_data.py"
    spec = importlib.util.spec_from_file_location("seed_data_mod", seed_path)
    assert spec is not None and spec.loader is not None
    seed_mod = importlib.util.module_from_spec(spec)
    sys.modules["seed_data_mod"] = seed_mod
    try:
        spec.loader.exec_module(seed_mod)

        calls: list[tuple[str, Any]] = []
        monkeypatch.setattr(seed_mod, "seed_supabase", lambda reset=False: (calls.append(("db", reset)) or (20, 8)))
        monkeypatch.setattr(seed_mod, "seed_vectors", lambda skip_vectors=False: (calls.append(("vec", skip_vectors)) or 5))
        monkeypatch.setattr(seed_mod, "close_client", lambda: calls.append(("close", None)))

        # --vectors-only skips Supabase seeding and close_client entirely.
        assert seed_mod.main(["--vectors-only"]) == 0
        assert calls == [("vec", False)]

        # Mutually exclusive flags are rejected.
        with pytest.raises(SystemExit) as exc1:
            seed_mod.main(["--vectors-only", "--skip-vectors"])
        assert exc1.value.code == 2

        with pytest.raises(SystemExit) as exc2:
            seed_mod.main(["--vectors-only", "--reset"])
        assert exc2.value.code == 2

        # Existing default behavior preserved.
        calls.clear()
        assert seed_mod.main([]) == 0
        assert calls == [("db", False), ("vec", False), ("close", None)]

        # Existing --skip-vectors behavior preserved.
        calls.clear()
        assert seed_mod.main(["--skip-vectors"]) == 0
        assert calls == [("db", False), ("vec", True), ("close", None)]
    finally:
        sys.modules.pop("seed_data_mod", None)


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
