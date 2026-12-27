from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _get_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if not raw or not raw.strip():
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    supabase_url: str
    supabase_secret_key: str
    ollama_base_url: str
    ollama_model: str
    ollama_embed_model: str
    ollama_timeout_seconds: int
    agent_max_steps: int
    vector_store_path: Path
    checkpoint_db_path: Path
    rest_api_allowlist: list[str]
    rest_api_timeout_seconds: float
    api_host: str
    api_port: int
    cors_origins: list[str]


def get_settings() -> Settings:
    default_vs = PROJECT_ROOT / "backend" / "data" / "vector_store.json"
    vs_raw = os.getenv("VECTOR_STORE_PATH", "").strip()
    vs_path = Path(vs_raw) if vs_raw else default_vs
    if not vs_path.is_absolute():
        vs_path = PROJECT_ROOT / vs_path

    default_ckpt = PROJECT_ROOT / "backend" / "data" / "checkpoints.sqlite"
    ckpt_raw = os.getenv("CHECKPOINT_DB_PATH", "").strip()
    ckpt_path = Path(ckpt_raw) if ckpt_raw else default_ckpt
    if not ckpt_path.is_absolute():
        ckpt_path = PROJECT_ROOT / ckpt_path

    # Support either explicit OLLAMA_BASE_URL or standard OLLAMA_HOST fallback
    ollama_url = os.getenv("OLLAMA_BASE_URL", "").strip()
    if not ollama_url:
        ollama_host = os.getenv("OLLAMA_HOST", "").strip()
        if ollama_host:
            ollama_url = (
                ollama_host
                if ollama_host.startswith(("http://", "https://"))
                else f"http://{ollama_host}"
            )
        else:
            ollama_url = "http://127.0.0.1:11434"

    # Prefer Supabase's new secret key (sb_secret_...), with fallback to legacy service_role env var.
    secret_key = (
        os.getenv("SUPABASE_SECRET_KEY", "").strip()
        or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    )

    return Settings(
        supabase_url=os.getenv("SUPABASE_URL", "").strip().rstrip("/"),
        supabase_secret_key=secret_key,
        ollama_base_url=ollama_url.rstrip("/"),
        ollama_model=os.getenv("OLLAMA_MODEL", "").strip() or "qwen2.5:3b",
        ollama_embed_model=os.getenv("OLLAMA_EMBED_MODEL", "").strip() or "nomic-embed-text",
        ollama_timeout_seconds=_get_int("OLLAMA_TIMEOUT_SECONDS", 60),
        agent_max_steps=_get_int("AGENT_MAX_STEPS", 8),
        vector_store_path=vs_path,
        checkpoint_db_path=ckpt_path,
        rest_api_allowlist=_get_list(
            "REST_API_ALLOWLIST",
            ["http://127.0.0.1:8000/health"],
        ),
        rest_api_timeout_seconds=min(max(_get_float("REST_API_TIMEOUT_SECONDS", 5.0), 1.0), 15.0),
        api_host=os.getenv("API_HOST", "").strip() or "127.0.0.1",
        api_port=_get_int("API_PORT", 8000),
        cors_origins=_get_list(
            "CORS_ORIGINS",
            ["http://localhost:5173", "http://127.0.0.1:5173"],
        ),
    )


settings = get_settings()
