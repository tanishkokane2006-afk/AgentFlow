from __future__ import annotations

from typing import Any, Callable

from postgrest.exceptions import APIError

from app.db import get_db, serialize_doc
from app.tasks.pagination import (
    decode_event_cursor,
    decode_int_cursor,
    decode_task_cursor,
    encode_event_cursor,
    encode_id_cursor,
    encode_task_cursor,
    slice_keyset_page,
)


class TaskConflictError(RuntimeError):
    """Raised when an optimistic concurrency guard or unique constraint fails."""


class TaskRepository:
    """Thin persistence layer over public.tasks with user isolation and optimistic status guards."""

    def __init__(self, db_provider: Callable[[], Any] | None = None) -> None:
        self._db_provider = db_provider or get_db

    def _db(self) -> Any:
        return self._db_provider()

    def create(self, doc: dict[str, Any]) -> dict[str, Any]:
        resp = self._db().table("tasks").insert(doc).execute()
        rows = resp.data or []
        if rows:
            return serialize_doc(rows[0])
        return serialize_doc(doc)

    def get(self, task_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        q = self._db().table("tasks").select("*").eq("task_id", task_id)
        if user_id:
            q = q.eq("user_id", user_id)
        resp = q.limit(1).execute()
        rows = resp.data or []
        return serialize_doc(rows[0]) if rows else None

    def find_by_idempotency_key(self, user_id: str, idempotency_key: str) -> dict[str, Any] | None:
        resp = (
            self._db()
            .table("tasks")
            .select("*")
            .eq("user_id", user_id)
            .eq("idempotency_key", idempotency_key)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
        return serialize_doc(rows[0]) if rows else None

    def list(
        self,
        limit: int = 30,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        items, _next_cursor, _has_more = self.list_page(
            limit=limit,
            user_id=user_id,
            status=status,
            cursor=None,
        )
        return items

    def list_page(
        self,
        limit: int = 30,
        user_id: str | None = None,
        status: str | None = None,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """Deterministic keyset pagination ordered by (created_at DESC, task_id DESC)."""
        capped = max(1, min(limit, 100))
        q = self._db().table("tasks").select("*")
        if user_id:
            q = q.eq("user_id", user_id)
        if status:
            q = q.eq("status", status)
        if cursor:
            c_ts, c_id = decode_task_cursor(cursor)
            q = q.or_(f"created_at.lt.{c_ts},and(created_at.eq.{c_ts},task_id.lt.{c_id})")
        resp = (
            q.order("created_at", desc=True)
            .order("task_id", desc=True)
            .limit(capped + 1)
            .execute()
        )
        rows = [serialize_doc(d) for d in (resp.data or [])]
        return slice_keyset_page(
            rows,
            capped,
            lambda r: encode_task_cursor(r["created_at"], r["task_id"]),
        )

    def update(
        self,
        task_id: str,
        updates: dict[str, Any],
        expected_status: str | None = None,
        user_id: str | None = None,
        extra_eq: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Update a task row; returns None if not found or guards (status/owner/lease) do not match."""
        q = self._db().table("tasks").update(updates).eq("task_id", task_id)
        if user_id:
            q = q.eq("user_id", user_id)
        if expected_status is not None:
            q = q.eq("status", expected_status)
        if extra_eq:
            for col, val in extra_eq.items():
                if val is None:
                    q = q.is_(col, "null")
                else:
                    q = q.eq(col, val)
        resp = q.execute()
        rows = resp.data or []
        return serialize_doc(rows[0]) if rows else None

    def upsert_draft(self, draft: dict[str, Any]) -> None:
        self._db().table("email_drafts").upsert(draft, on_conflict="draft_id").execute()

    def list_pending_audit_drafts(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return email_drafts still in pending_approval for startup/loop reconciliation."""
        capped = max(1, min(limit, 100))
        resp = (
            self._db()
            .table("email_drafts")
            .select("*")
            .eq("status", "pending_approval")
            .limit(capped)
            .execute()
        )
        return [serialize_doc(r) for r in (resp.data or [])]

    @staticmethod
    def _unwrap_rpc_task(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        raw_task = row.get("task_row")
        if isinstance(raw_task, dict):
            return serialize_doc(raw_task)
        return None

    def create_task_with_outbox_atomic(
        self,
        task_id: str,
        session_id: str,
        user_id: str | None,
        prompt: str,
        max_steps: int,
        max_attempts: int,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically create a queued task + task_events + event_bus outbox row."""
        resp = (
            self._db()
            .rpc(
                "create_task_with_outbox",
                {
                    "p_task_id": task_id,
                    "p_session_id": session_id,
                    "p_user_id": user_id,
                    "p_prompt": prompt,
                    "p_max_steps": int(max_steps),
                    "p_max_attempts": int(max_attempts),
                    "p_idempotency_key": idempotency_key,
                },
            )
            .execute()
        )
        rows = resp.data or []
        if not rows:
            raise RuntimeError("create_task_with_outbox RPC returned no rows.")
        task_doc = self._unwrap_rpc_task(rows[0])
        if task_doc is None:
            raise RuntimeError("create_task_with_outbox RPC returned an invalid task_row.")
        return task_doc, bool(rows[0].get("is_replay", False))

    def submit_task_approval_atomic(
        self,
        task_id: str,
        user_id: str | None,
        decision: str,
        note: str | None = None,
        idempotency_key: str | None = None,
        resume_attempts: int = 3,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically record approval/rejection + task_events + event_bus outbox row."""
        resp = (
            self._db()
            .rpc(
                "submit_task_approval_atomic",
                {
                    "p_task_id": task_id,
                    "p_user_id": user_id,
                    "p_decision": decision,
                    "p_note": note,
                    "p_idempotency_key": idempotency_key,
                    "p_resume_attempts": int(resume_attempts),
                },
            )
            .execute()
        )
        rows = resp.data or []
        if not rows or not rows[0].get("outcome"):
            raise RuntimeError("submit_task_approval_atomic RPC returned no outcome.")
        outcome = str(rows[0]["outcome"])
        return outcome, self._unwrap_rpc_task(rows[0])

    def cancel_task_atomic(
        self,
        task_id: str,
        user_id: str | None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically cancel a task + record task.cancelled event + event_bus outbox row."""
        resp = (
            self._db()
            .rpc(
                "cancel_task_atomic",
                {"p_task_id": task_id, "p_user_id": user_id},
            )
            .execute()
        )
        rows = resp.data or []
        if not rows or not rows[0].get("outcome"):
            raise RuntimeError("cancel_task_atomic RPC returned no outcome.")
        outcome = str(rows[0]["outcome"])
        return outcome, self._unwrap_rpc_task(rows[0])

    def retry_task_atomic(
        self,
        task_id: str,
        user_id: str | None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically manually retry a failed/non-approval cancelled task + lifecycle event."""
        resp = (
            self._db()
            .rpc(
                "retry_task_atomic",
                {"p_task_id": task_id, "p_user_id": user_id},
            )
            .execute()
        )
        rows = resp.data or []
        if not rows or not rows[0].get("outcome"):
            raise RuntimeError("retry_task_atomic RPC returned no outcome.")
        outcome = str(rows[0]["outcome"])
        return outcome, self._unwrap_rpc_task(rows[0])

    def commit_task_transition_atomic(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        updates: dict[str, Any],
        event_type: str,
        event_payload: dict[str, Any] | None = None,
        draft_payload: dict[str, Any] | None = None,
        retry_record: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically commit fenced task update + task_events + retry history + outbox rows."""
        resp = (
            self._db()
            .rpc(
                "commit_task_transition",
                {
                    "p_task_id": task_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_updates": updates,
                    "p_event_type": event_type,
                    "p_event_payload": event_payload or {},
                    "p_draft_payload": draft_payload,
                    "p_retry_record": retry_record,
                },
            )
            .execute()
        )
        return bool(resp.data)

    def append_execution_log(
        self,
        task_id: str,
        level: str,
        component: str,
        message: str,
        attempt_number: int | None = None,
        worker_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._db().table("task_execution_logs").insert(
            {
                "task_id": task_id,
                "attempt_number": attempt_number,
                "worker_id": worker_id,
                "level": level,
                "component": component,
                "message": message[:1000],
                "metadata": metadata or {},
            }
        ).execute()

    def list_task_events(
        self,
        task_id: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        capped = max(1, min(limit, 100))
        q = self._db().table("task_events").select("*").eq("task_id", task_id)
        if cursor:
            c_ts, c_id = decode_event_cursor(cursor)
            q = q.or_(f"created_at.gt.{c_ts},and(created_at.eq.{c_ts},event_id.gt.{c_id})")
        resp = (
            q.order("created_at", desc=False)
            .order("event_id", desc=False)
            .limit(capped + 1)
            .execute()
        )
        rows = [serialize_doc(r) for r in (resp.data or [])]
        return slice_keyset_page(
            rows,
            capped,
            lambda r: encode_event_cursor(r["created_at"], r["event_id"]),
        )

    def list_execution_logs(
        self,
        task_id: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        capped = max(1, min(limit, 100))
        q = self._db().table("task_execution_logs").select("*").eq("task_id", task_id)
        if cursor:
            last_id = decode_int_cursor(cursor, key="log_id")
            q = q.gt("log_id", last_id)
        resp = q.order("log_id", desc=False).limit(capped + 1).execute()
        rows = [serialize_doc(r) for r in (resp.data or [])]
        return slice_keyset_page(rows, capped, lambda r: encode_id_cursor("log_id", int(r["log_id"])))

    def list_retry_history(
        self,
        task_id: str,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        capped = max(1, min(limit, 100))
        q = self._db().table("task_retry_history").select("*").eq("task_id", task_id)
        if cursor:
            last_id = decode_int_cursor(cursor, key="retry_id")
            q = q.gt("retry_id", last_id)
        resp = q.order("retry_id", desc=False).limit(capped + 1).execute()
        rows = [serialize_doc(r) for r in (resp.data or [])]
        return slice_keyset_page(rows, capped, lambda r: encode_id_cursor("retry_id", int(r["retry_id"])))

    def get_system_metrics(self) -> dict[str, Any]:
        """Fetch compact aggregate task/outbox/lease metrics from get_system_metrics() RPC."""
        resp = self._db().rpc("get_system_metrics", {}).execute()
        data = resp.data
        return data if isinstance(data, dict) else {}

    @staticmethod
    def is_unique_violation(exc: Exception) -> bool:
        if isinstance(exc, APIError):
            code = getattr(exc, "code", None)
            msg = str(exc).lower()
            return code == "23505" or "duplicate key" in msg or "unique constraint" in msg
        return False
