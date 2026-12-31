from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable

import httpx
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.config import settings

MAX_TOP_K = 5
DEFAULT_TOP_K = 3
MAX_QUERY_CHARS = 500

EmbedFn = Callable[[str], list[float]]


def _validate_vector(raw: Any, label: str = "embedding") -> list[float]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{label} must be a non-empty list of finite numbers.")
    out: list[float] = []
    for idx, val in enumerate(raw):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{label} contains a non-numeric value at index {idx}.")
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"{label} contains a non-finite value (NaN/Inf) at index {idx}.")
        out.append(fval)
    return out


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in a):
        return 0.0
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x)) for x in b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def ollama_embed_text(text: str) -> list[float]:
    """Generate an embedding vector using the local Ollama embedding model."""
    url = f"{settings.ollama_base_url}/api/embeddings"
    try:
        resp = httpx.post(
            url,
            json={"model": settings.ollama_embed_model, "prompt": text},
            timeout=settings.ollama_timeout_seconds,
        )
        resp.raise_for_status()
        data = resp.json()
        emb = data.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise RuntimeError("Ollama returned an empty embedding vector.")
        return _validate_vector(emb, "Ollama embedding")
    except httpx.ConnectError as exc:
        raise RuntimeError(
            f"Ollama is unreachable at {settings.ollama_base_url}. Start Ollama and try again."
        ) from exc
    except httpx.TimeoutException as exc:
        raise RuntimeError("Timed out while generating embeddings from Ollama.") from exc
    except httpx.HTTPStatusError as exc:
        detail = ""
        try:
            detail = exc.response.json().get("error", "")
        except Exception:
            detail = exc.response.text[:160]
        raise RuntimeError(
            f"Ollama embedding request failed ({exc.response.status_code}): {detail or 'model error'}"
        ) from exc


class LocalVectorStore:
    """Minimal JSON-persisted local vector store using cosine similarity."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.exists()

    def load_with_metadata(self) -> tuple[str | None, list[dict[str, Any]]]:
        if not self.path.exists():
            return None, []
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("documents"), list):
            return None, []
        raw_model = data.get("embedding_model")
        model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
        return model, data["documents"]

    def load(self) -> list[dict[str, Any]]:
        _, docs = self.load_with_metadata()
        return docs

    def save(self, documents: list[dict[str, Any]], model_name: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        payload = {"embedding_model": model_name, "documents": documents}
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f)
        tmp_path.replace(self.path)

    def build_and_save(
        self,
        raw_docs: list[dict[str, str]],
        embed_fn: EmbedFn = ollama_embed_text,
        model_name: str | None = None,
    ) -> int:
        indexed: list[dict[str, Any]] = []
        for doc in raw_docs:
            text_for_embedding = f"{doc['title']}\nCategory: {doc['category']}\n{doc['content']}"
            vector = _validate_vector(embed_fn(text_for_embedding), f"Document '{doc['id']}' embedding")
            indexed.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "category": doc["category"],
                    "content": doc["content"],
                    "embedding": vector,
                }
            )
        self.save(indexed, model_name or settings.ollama_embed_model)
        return len(indexed)

    def search(
        self,
        query: str,
        top_k: int = DEFAULT_TOP_K,
        embed_fn: EmbedFn = ollama_embed_text,
        expected_model: str | None = None,
    ) -> list[dict[str, Any]]:
        stored_model, docs = self.load_with_metadata()
        if not docs:
            raise FileNotFoundError(
                "Local vector store is empty or missing. Run backend/scripts/seed_data.py first."
            )
        configured_model = (
            settings.ollama_embed_model if expected_model is None else expected_model
        ).strip()
        # Preserve backward compatibility when stored model metadata is absent.
        if stored_model and configured_model and stored_model != configured_model:
            raise ValueError(
                f"Vector store embedding model mismatch: store was built with '{stored_model}', "
                f"but configured OLLAMA_EMBED_MODEL is '{configured_model}'. "
                "Regenerate the vector store by running: "
                "backend\\.venv\\Scripts\\python.exe backend\\scripts\\seed_data.py"
            )
        q_vec = _validate_vector(embed_fn(query), "Query embedding")
        scored: list[dict[str, Any]] = []
        for doc in docs:
            doc_id = doc.get("id", "unknown")
            doc_vec = _validate_vector(doc.get("embedding"), f"Document '{doc_id}' embedding")
            if len(doc_vec) != len(q_vec):
                raise ValueError(
                    f"Vector store dimension mismatch for document '{doc_id}': "
                    f"stored {len(doc_vec)} dims, query produced {len(q_vec)} dims. "
                    "Regenerate the vector store with backend\\scripts\\seed_data.py."
                )
            score = cosine_similarity(q_vec, doc_vec)
            scored.append(
                {
                    "id": doc_id,
                    "title": doc["title"],
                    "category": doc["category"],
                    "content": doc["content"],
                    "score": round(score, 4),
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:top_k]


_embed_fn: EmbedFn = ollama_embed_text
_store_path: Path | None = None


def set_document_search_deps(
    embed_fn: EmbedFn | None = None,
    store_path: Path | None = None,
) -> None:
    """Override embedding function or vector store path (used by tests)."""
    global _embed_fn, _store_path
    if embed_fn is not None:
        _embed_fn = embed_fn
    if store_path is not None:
        _store_path = store_path


def reset_document_search_deps() -> None:
    global _embed_fn, _store_path
    _embed_fn = ollama_embed_text
    _store_path = None


def execute_document_search(query: str, top_k: int = DEFAULT_TOP_K) -> dict[str, Any]:
    if not isinstance(query, str) or len(query.strip()) < 2:
        return {
            "ok": False,
            "error": "Query must be a non-empty string (at least 2 characters).",
            "results": [],
        }
    clean_query = query.strip()
    if len(clean_query) > MAX_QUERY_CHARS:
        return {
            "ok": False,
            "error": f"Query exceeds max length ({MAX_QUERY_CHARS} characters).",
            "results": [],
        }
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
        return {"ok": False, "error": "top_k must be a positive integer.", "results": []}
    capped_k = min(top_k, MAX_TOP_K)

    store = LocalVectorStore(_store_path or settings.vector_store_path)
    try:
        matches = store.search(query=clean_query, top_k=capped_k, embed_fn=_embed_fn)
        return {
            "ok": True,
            "query": clean_query,
            "top_k": capped_k,
            "count": len(matches),
            "results": matches,
        }
    except (FileNotFoundError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc), "results": []}


class DocumentSearchInput(BaseModel):
    query: str = Field(
        ...,
        min_length=2,
        max_length=MAX_QUERY_CHARS,
        description="Natural language search query for policies, guidelines, or FAQs.",
    )
    top_k: int = Field(
        default=DEFAULT_TOP_K,
        ge=1,
        le=MAX_TOP_K,
        description=f"Number of matching documents to return (max {MAX_TOP_K}).",
    )


@tool("document_search", args_schema=DocumentSearchInput)
def document_search_tool(query: str, top_k: int = DEFAULT_TOP_K) -> str:
    """WHEN TO USE: Semantic search over company hiring policies, interview process guidelines,
    candidate outreach policy, remote/internship/PPO FAQ, and candidate privacy FAQ.
    WHEN NOT TO USE: Do NOT use for looking up specific candidates or job postings (use db_query).
    Do NOT use to draft or send emails (use email_draft).
    """
    payload = execute_document_search(query=query, top_k=top_k)
    return json.dumps(payload)
