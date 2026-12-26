from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
from postgrest.exceptions import APIError
from supabase import Client, create_client

from app.config import settings

_client: Client | None = None


class DatabaseError(RuntimeError):
    """Raised when Supabase database configuration or requests fail."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_client() -> Client:
    """Return a singleton backend Supabase client initialized with the secret key."""
    global _client
    if _client is not None:
        return _client
    if not settings.supabase_url:
        raise DatabaseError("SUPABASE_URL is not configured in .env.")
    if not settings.supabase_secret_key:
        raise DatabaseError("SUPABASE_SECRET_KEY is not configured in .env.")
    _client = create_client(settings.supabase_url, settings.supabase_secret_key)
    return _client


def get_db() -> Client:
    """Alias returning the configured Supabase client."""
    return get_client()


def close_client() -> None:
    global _client
    _client = None


def ping_supabase() -> tuple[bool, str | None]:
    """Verify Supabase configuration and database reachability."""
    try:
        client = get_client()
        client.table("candidates").select("id").limit(1).execute()
        return True, None
    except DatabaseError as exc:
        return False, str(exc)
    except (APIError, httpx.HTTPError, ValueError, RuntimeError) as exc:
        return False, f"Supabase unreachable: {type(exc).__name__}"


def serialize_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in doc.items():
        if key == "id":
            continue
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif isinstance(value, list):
            out[key] = [serialize_doc(v) if isinstance(v, dict) else v for v in value]
        elif isinstance(value, dict):
            out[key] = serialize_doc(value)
        else:
            out[key] = value
    return out
