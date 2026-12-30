from __future__ import annotations

import logging
from typing import Any, Callable, Protocol

from app.db import get_db, serialize_doc
from app.tasks.retry_policy import compute_backoff_seconds

logger = logging.getLogger("agentflow.outbox")

DRAFT_AUDIT_DESTINATION = "internal_draft_audit"
EVENT_BUS_DESTINATION = "event_bus"


class OutboxStore(Protocol):
    """Abstraction over PostgreSQL outbox RPCs for clean unit testing."""

    def recover_expired(self, destination: str, max_batch: int = 50) -> int: ...

    def claim_events(
        self,
        worker_id: str,
        destination: str,
        limit: int = 10,
        lease_seconds: int = 60,
    ) -> list[dict[str, Any]]: ...

    def apply_draft_audit(
        self,
        event_id: str,
        worker_id: str,
        lease_token: str,
    ) -> bool: ...

    def fail_event(
        self,
        event_id: str,
        worker_id: str,
        lease_token: str,
        error: str,
        backoff_seconds: float,
    ) -> str | None: ...


class PostgresOutboxStore:
    """Supabase/PostgreSQL RPC-backed transactional outbox store."""

    def __init__(self, db_provider: Callable[[], Any] | None = None) -> None:
        self._db_provider = db_provider or get_db

    def _db(self) -> Any:
        return self._db_provider()

    def recover_expired(self, destination: str = DRAFT_AUDIT_DESTINATION, max_batch: int = 50) -> int:
        resp = (
            self._db()
            .rpc(
                "recover_expired_outbox_events",
                {"p_destination": destination, "p_max_batch": int(max_batch)},
            )
            .execute()
        )
        return int(resp.data or 0)

    def claim_events(
        self,
        worker_id: str,
        destination: str = DRAFT_AUDIT_DESTINATION,
        limit: int = 10,
        lease_seconds: int = 60,
    ) -> list[dict[str, Any]]:
        resp = (
            self._db()
            .rpc(
                "claim_outbox_events",
                {
                    "p_worker_id": worker_id,
                    "p_destination": destination,
                    "p_limit": int(limit),
                    "p_lease_seconds": int(lease_seconds),
                },
            )
            .execute()
        )
        return [serialize_doc(r) for r in (resp.data or [])]

    def apply_draft_audit(
        self,
        event_id: str,
        worker_id: str,
        lease_token: str,
    ) -> bool:
        resp = (
            self._db()
            .rpc(
                "apply_draft_audit_outbox",
                {
                    "p_event_id": event_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                },
            )
            .execute()
        )
        return bool(resp.data)

    def fail_event(
        self,
        event_id: str,
        worker_id: str,
        lease_token: str,
        error: str,
        backoff_seconds: float,
    ) -> str | None:
        resp = (
            self._db()
            .rpc(
                "fail_outbox_event",
                {
                    "p_event_id": event_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_error": error[:500],
                    "p_backoff_seconds": float(backoff_seconds),
                },
            )
            .execute()
        )
        return str(resp.data) if resp.data is not None else None


class OutboxProcessor:
    """Delivers ONLY destination='internal_draft_audit' outbox events in Phase 4.

    destination='event_bus' rows are intentionally left untouched for Phase 6 Kafka relay.
    """

    def __init__(
        self,
        store: OutboxStore,
        worker_id: str,
        lease_seconds: int = 60,
        batch_size: int = 10,
        retry_base_seconds: float = 5.0,
        retry_max_seconds: float = 300.0,
    ) -> None:
        self.store = store
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds

    def process_once(self) -> dict[str, int]:
        counts = {"recovered_dlq": 0, "delivered": 0, "failed": 0, "dead_letter": 0, "stale": 0}
        counts["recovered_dlq"] = self.store.recover_expired(
            destination=DRAFT_AUDIT_DESTINATION,
            max_batch=50,
        )
        events = self.store.claim_events(
            worker_id=self.worker_id,
            destination=DRAFT_AUDIT_DESTINATION,
            limit=self.batch_size,
            lease_seconds=self.lease_seconds,
        )
        for ev in events:
            event_id = str(ev["event_id"])
            lease_token = str(ev.get("lease_token") or "")
            attempt = int(ev.get("attempt_count") or 1)
            try:
                ok = self.store.apply_draft_audit(
                    event_id=event_id,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                )
                if ok:
                    counts["delivered"] += 1
                else:
                    counts["stale"] += 1
            except Exception as exc:
                backoff = compute_backoff_seconds(
                    attempt=attempt,
                    base_seconds=self.retry_base_seconds,
                    max_seconds=self.retry_max_seconds,
                )
                result = self.store.fail_event(
                    event_id=event_id,
                    worker_id=self.worker_id,
                    lease_token=lease_token,
                    error=f"Outbox delivery error ({type(exc).__name__})",
                    backoff_seconds=backoff,
                )
                if result == "dead_letter":
                    counts["dead_letter"] += 1
                    logger.error("Outbox event %s moved to dead_letter.", event_id)
                elif result == "failed":
                    counts["failed"] += 1
                else:
                    counts["stale"] += 1
        return counts
