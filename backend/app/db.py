from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
from postgrest.exceptions import APIError
from supabase import Client, create_client
from supabase.lib.client_options import SyncClientOptions

from app.config import settings

_client: Client | None = None


class DatabaseError(RuntimeError):
    """Raised when Supabase database configuration or requests fail."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_client() -> Client:
    if not settings.supabase_url:
        raise DatabaseError("SUPABASE_URL is not configured in .env.")
    if not settings.supabase_secret_key:
        raise DatabaseError("SUPABASE_SECRET_KEY is not configured in .env.")
    return create_client(
        settings.supabase_url,
        settings.supabase_secret_key,
        options=SyncClientOptions(persist_session=False, auto_refresh_token=False),
    )


def get_client() -> Client:
    """Return a singleton backend Supabase client for DB operations only.

    Never call auth.sign_in_with_password() or auth.sign_up() on this singleton,
    because supabase-py mutates the client's Authorization header to the signed-in
    user's JWT, which would break secret-key DB access across all requests.
    """
    global _client
    if _client is None:
        _client = _make_client()
    return _client


def create_auth_client() -> Client:
    """Return a fresh, isolated Supabase client for per-request Auth calls."""
    return _make_client()


def get_db() -> Client:
    """Alias returning the configured Supabase DB client."""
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
