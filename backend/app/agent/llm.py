from __future__ import annotations

import httpx
from langchain_ollama import ChatOllama

from app.config import settings


def create_chat_model(with_tools: list | None = None):
    """Create a configured ChatOllama instance with optional tool binding."""
    llm = ChatOllama(
        model=settings.ollama_model,
        base_url=settings.ollama_base_url,
        temperature=0,
        timeout=settings.ollama_timeout_seconds,
    )
    if with_tools:
        return llm.bind_tools(with_tools)
    return llm


def format_llm_error(exc: Exception) -> str:
    """Convert raw Ollama/HTTP/LLM exceptions into safe, user-facing messages."""
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, (httpx.ConnectError, ConnectionError)) or "connection refused" in low or "failed to connect" in low:
        return (
            f"Ollama is unreachable at {settings.ollama_base_url}. "
            "Make sure Ollama is running and retry."
        )
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)) or "timed out" in low or "timeout" in low:
        return (
            f"The local model '{settings.ollama_model}' timed out after "
            f"{settings.ollama_timeout_seconds}s. Try a simpler request or retry."
        )
    if "not found" in low and ("model" in low or "404" in low):
        return (
            f"Ollama model '{settings.ollama_model}' is not installed. "
            f"Pull it with: ollama pull {settings.ollama_model}"
        )
    if "does not support tools" in low:
        return (
            f"Model '{settings.ollama_model}' does not support tool calling. "
            "Switch OLLAMA_MODEL to a tool-capable model such as qwen2.5:3b."
        )
    return f"Model error ({type(exc).__name__}): unable to complete the request cleanly."


def check_ollama_health() -> tuple[bool, bool, bool, dict]:
    """Return (ollama_ok, model_available, embed_model_available, details)."""
    try:
        resp = httpx.get(f"{settings.ollama_base_url}/api/tags", timeout=5)
        resp.raise_for_status()
        models = [m.get("name", "") for m in resp.json().get("models", [])]

        def _has_model(target: str) -> bool:
            target_base = target.split(":")[0]
            return any(m == target or m == f"{target}:latest" or m.split(":")[0] == target_base for m in models)

        return (
            True,
            _has_model(settings.ollama_model),
            _has_model(settings.ollama_embed_model),
            {"base_url": settings.ollama_base_url, "installed_models": models},
        )
    except httpx.HTTPError as exc:
        return (
            False,
            False,
            False,
            {"base_url": settings.ollama_base_url, "error": type(exc).__name__},
        )
