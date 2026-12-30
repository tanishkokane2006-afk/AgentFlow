from __future__ import annotations

from typing import Any, Callable, Protocol

from app.db import get_db, serialize_doc


class TaskQueue(Protocol):
    """Queue abstraction so Phase 6 can plug in Kafka without rewriting the worker loop."""

    def claim_next(self, worker_id: str, lease_seconds: int) -> dict[str, Any] | None: ...

    def renew_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        lease_seconds: int,
    ) -> bool: ...

    def release_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        reason: str = "Worker shutting down gracefully",
    ) -> bool: ...

    def recover_expired(self, max_batch: int = 50) -> int: ...


class PostgresTaskQueue:
    """Supabase/PostgreSQL RPC-backed atomic queue using FOR UPDATE SKIP LOCKED."""

    def __init__(self, db_provider: Callable[[], Any] | None = None) -> None:
        self._db_provider = db_provider or get_db

    def _db(self) -> Any:
        return self._db_provider()

    def claim_next(self, worker_id: str, lease_seconds: int) -> dict[str, Any] | None:
        resp = (
            self._db()
            .rpc(
                "claim_next_task",
                {"p_worker_id": worker_id, "p_lease_seconds": int(lease_seconds)},
            )
            .execute()
        )
        rows = resp.data or []
        return serialize_doc(rows[0]) if rows else None

    def renew_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        lease_seconds: int,
    ) -> bool:
        resp = (
            self._db()
            .rpc(
                "renew_task_lease",
                {
                    "p_task_id": task_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_lease_seconds": int(lease_seconds),
                },
            )
            .execute()
        )
        return bool(resp.data)

    def release_lease(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        reason: str = "Worker shutting down gracefully",
    ) -> bool:
        resp = (
            self._db()
            .rpc(
                "release_task_lease",
                {
                    "p_task_id": task_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_reason": reason,
                },
            )
            .execute()
        )
        return bool(resp.data)

    def recover_expired(self, max_batch: int = 50) -> int:
        resp = (
            self._db()
            .rpc("recover_expired_leases", {"p_max_batch": int(max_batch)})
            .execute()
        )
        return int(resp.data or 0)
