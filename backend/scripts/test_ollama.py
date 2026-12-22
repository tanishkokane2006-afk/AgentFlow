from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_ollama import ChatOllama

from app.config import settings


@tool
def stub_lookup(collection: str, min_cgpa: float = 0.0) -> str:
    """Look up sample candidates from a collection. Use when asked about candidates."""
    return json.dumps({"collection": collection, "min_cgpa": min_cgpa, "count": 2})


def main() -> int:
    print(f"Checking Ollama at {settings.ollama_base_url}")
    print(f"Chat model:  {settings.ollama_model}")
    print(f"Embed model: {settings.ollama_embed_model}")

    try:
        r = httpx.get(f"{settings.ollama_base_url}/api/tags", timeout=10)
        r.raise_for_status()
        models = [m.get("name", "") for m in r.json().get("models", [])]
        print(f"Installed models: {models}")
    except Exception as exc:
        print(f"ERROR: Could not reach Ollama: {exc}")
        return 1

    # Test 1: embeddings
    try:
        t0 = time.perf_counter()
        er = httpx.post(
            f"{settings.ollama_base_url}/api/embeddings",
            json={"model": settings.ollama_embed_model, "prompt": "Python hiring policy"},
            timeout=30,
        )
        er.raise_for_status()
        emb = er.json().get("embedding", [])
        print(f"[OK] Embedding length={len(emb)} in {int((time.perf_counter() - t0) * 1000)}ms")
    except Exception as exc:
        print(f"[FAIL] Embeddings failed: {exc}")
        return 2

    # Test 2: tool calling
    try:
        t0 = time.perf_counter()
        llm = ChatOllama(
            model=settings.ollama_model,
            base_url=settings.ollama_base_url,
            temperature=0,
            timeout=settings.ollama_timeout_seconds,
        ).bind_tools([stub_lookup])
        resp = llm.invoke(
            [HumanMessage(content="Look up candidates with CGPA above 8.0 using stub_lookup.")]
        )
        ms = int((time.perf_counter() - t0) * 1000)
        print(f"[OK] Tool calling response in {ms}ms")
        print(f"     tool_calls={resp.tool_calls}")
        print(f"     content={resp.content!r}")
        if not resp.tool_calls:
            print("[WARN] Model did not emit a tool call!")
            return 3
    except Exception as exc:
        print(f"[FAIL] Tool calling failed: {exc}")
        return 4

    print("ALL OLLAMA CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
