from __future__ import annotations

from dataclasses import dataclass

import httpx
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from supabase_auth.errors import AuthApiError, AuthError

from app.db import DatabaseError, create_auth_client

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthUser:
    id: str
    email: str


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> AuthUser:
    """Verify the caller's Supabase Auth Bearer JWT on every protected endpoint."""
    if not credentials or credentials.scheme.lower() != "bearer" or not credentials.credentials.strip():
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please sign in.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials.strip()
    try:
        client = create_auth_client()
        resp = client.auth.get_user(token)
        user = getattr(resp, "user", None)
        if not user or not getattr(user, "id", None):
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired session token. Please sign in again.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return AuthUser(id=str(user.id), email=str(getattr(user, "email", "") or ""))
    except HTTPException:
        raise
    except (AuthApiError, AuthError):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session token. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except DatabaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except (httpx.HTTPError, RuntimeError, ValueError):
        raise HTTPException(
            status_code=401,
            detail="Could not verify session token. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )
