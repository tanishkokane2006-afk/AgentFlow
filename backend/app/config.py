from dataclasses import dataclass
import os
from pathlib import Path
import socket
import uuid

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


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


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
    api_enable_checkpointer: bool
    api_use_atomic_rpcs: bool
    cors_origins: list[str]
    worker_id: str
    worker_poll_interval_seconds: float
    worker_lease_seconds: int
    worker_heartbeat_interval_seconds: float
    worker_task_timeout_seconds: float
    worker_shutdown_grace_seconds: float
    worker_drain_seconds: float
    worker_retry_base_seconds: float
    worker_retry_max_seconds: float
    worker_max_attempts: int
    redis_enabled: bool
    redis_url: str
    redis_cache_ttl_active_seconds: int
    redis_cache_ttl_terminal_seconds: int
    redis_connect_timeout_seconds: float
    redis_socket_timeout_seconds: float
    redis_circuit_breaker_threshold: int
    redis_circuit_breaker_cooldown_seconds: float
    log_level: str
    log_format: str
    app_env: str
    metrics_auth_token: str
    metrics_require_auth: bool
    worker_health_host: str
    worker_health_port: int
    worker_stale_loop_seconds: float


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
        api_enable_checkpointer=_get_bool("API_ENABLE_CHECKPOINTER", False),
        api_use_atomic_rpcs=_get_bool("API_USE_ATOMIC_RPCS", False),
        cors_origins=_get_list(
            "CORS_ORIGINS",
            ["http://localhost:5173", "http://127.0.0.1:5173"],
        ),
        worker_id=os.getenv("WORKER_ID", "").strip()
        or f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}",
        worker_poll_interval_seconds=max(_get_float("WORKER_POLL_INTERVAL_SECONDS", 2.0), 0.1),
        worker_lease_seconds=min(max(_get_int("WORKER_LEASE_SECONDS", 60), 10), 600),
        worker_heartbeat_interval_seconds=max(
            _get_float("WORKER_HEARTBEAT_INTERVAL_SECONDS", 15.0), 1.0
        ),
        worker_task_timeout_seconds=max(_get_float("WORKER_TASK_TIMEOUT_SECONDS", 120.0), 1.0),
        worker_shutdown_grace_seconds=max(_get_float("WORKER_SHUTDOWN_GRACE_SECONDS", 30.0), 0.5),
        worker_drain_seconds=max(_get_float("WORKER_DRAIN_SECONDS", 10.0), 0.2),
        worker_retry_base_seconds=max(_get_float("WORKER_RETRY_BASE_SECONDS", 5.0), 0.5),
        worker_retry_max_seconds=max(_get_float("WORKER_RETRY_MAX_SECONDS", 300.0), 1.0),
        worker_max_attempts=max(_get_int("WORKER_MAX_ATTEMPTS", 3), 1),
        redis_enabled=_get_bool("REDIS_ENABLED", False),
        redis_url=os.getenv("REDIS_URL", "").strip(),
        redis_cache_ttl_active_seconds=max(_get_int("REDIS_CACHE_TTL_ACTIVE_SECONDS", 15), 1),
        redis_cache_ttl_terminal_seconds=max(_get_int("REDIS_CACHE_TTL_TERMINAL_SECONDS", 300), 1),
        redis_connect_timeout_seconds=max(_get_float("REDIS_CONNECT_TIMEOUT_SECONDS", 0.5), 0.1),
        redis_socket_timeout_seconds=max(_get_float("REDIS_SOCKET_TIMEOUT_SECONDS", 0.5), 0.1),
        redis_circuit_breaker_threshold=max(_get_int("REDIS_CIRCUIT_BREAKER_THRESHOLD", 3), 1),
        redis_circuit_breaker_cooldown_seconds=max(
            _get_float("REDIS_CIRCUIT_BREAKER_COOLDOWN_SECONDS", 15.0), 1.0
        ),
        log_level=os.getenv("LOG_LEVEL", "").strip().upper() or "INFO",
        log_format=os.getenv("LOG_FORMAT", "").strip().lower() or "text",
        app_env=os.getenv("APP_ENV", "").strip().lower() or "development",
        metrics_auth_token=os.getenv("METRICS_AUTH_TOKEN", "").strip(),
        metrics_require_auth=_get_bool("METRICS_REQUIRE_AUTH", False),
        worker_health_host=os.getenv("WORKER_HEALTH_HOST", "").strip() or "127.0.0.1",
        worker_health_port=max(_get_int("WORKER_HEALTH_PORT", 0), 0),
        worker_stale_loop_seconds=max(_get_float("WORKER_STALE_LOOP_SECONDS", 180.0), 5.0),
    )


settings = get_settings()
