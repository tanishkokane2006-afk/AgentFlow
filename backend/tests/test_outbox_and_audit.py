from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from typing import Any
import uuid

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from app.agent import runner as runner_mod
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.main import create_app
from app.tasks.outbox import (
    DRAFT_AUDIT_DESTINATION,
    EVENT_BUS_DESTINATION,
    OutboxProcessor,
)
from app.tasks.pagination import (
    InvalidCursorError,
    decode_event_cursor,
    decode_task_cursor,
    encode_event_cursor,
    encode_task_cursor,
)
from app.worker import TaskWorker
from tests.test_worker import InMemoryLeaseQueue, ScriptedLLM


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat()


class InMemoryOutboxAndAuditStore:
    """Mocked RPC store simulating Phase 4 PostgreSQL transaction boundaries.

    NOTE: This validates Python application logic, fencing invariants, monotonic versioning,
    destination scoping, and pagination — NOT live PostgreSQL 17 SQL execution.
    """

    def __init__(self, now_fn=None) -> None:
        self._lock = threading.Lock()
        self._now_fn = now_fn or _now
        self.tasks: dict[str, dict[str, Any]] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = []
        self.retries: list[dict[str, Any]] = []
        self.outbox: dict[str, dict[str, Any]] = {}
        self._dedupe_keys: set[str] = set()
        self._log_seq = 0
        self._retry_seq = 0

    def get(self, task_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            row = self.tasks.get(task_id)
            if not row or (user_id and row.get("user_id") != user_id):
                return None
            return dict(row)

    def update(self, task_id: str, updates: dict[str, Any], expected_status=None, user_id=None, extra_eq=None):
        with self._lock:
            row = self.tasks.get(task_id)
            if not row:
                return None
            if user_id and row.get("user_id") != user_id:
                return None
            if expected_status is not None and row.get("status") != expected_status:
                return None
            if extra_eq:
                for k, v in extra_eq.items():
                    if v is None and row.get(k) is not None:
                        return None
                    if v is not None and row.get(k) != v:
                        return None
            row.update(updates)
            return dict(row)

    def upsert_draft(self, draft: dict[str, Any]) -> None:
        with self._lock:
            self.drafts[draft["draft_id"]] = dict(draft)

    def append_execution_log(self, task_id, level, component, message, attempt_number=None, worker_id=None, metadata=None):
        with self._lock:
            self._log_seq += 1
            self.logs.append(
                {
                    "log_id": self._log_seq,
                    "task_id": task_id,
                    "attempt_number": attempt_number,
                    "worker_id": worker_id,
                    "level": level,
                    "component": component,
                    "message": message,
                    "metadata": dict(metadata or {}),
                    "created_at": _iso(self._now_fn()),
                }
            )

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
        """Simulates ONE atomic PG transaction: rolls back ALL writes if fence fails."""
        with self._lock:
            row = self.tasks.get(task_id)
            if (
                not row
                or row.get("status") != "running"
                or row.get("worker_id") != worker_id
                or row.get("lease_token") != lease_token
            ):
                return False

            now = _iso(self._now_fn())
            row.update(updates)
            row["worker_id"] = None
            row["lease_token"] = None
            row["lease_expires_at"] = None
            row["heartbeat_at"] = None
            row["updated_at"] = now

            if updates.get("status") in ("completed", "rejected", "failed"):
                row["completed_at"] = now

            self.events.append(
                {
                    "event_id": str(uuid.uuid4()),
                    "task_id": task_id,
                    "user_id": row.get("user_id"),
                    "event_type": event_type,
                    "from_status": "running",
                    "to_status": updates["status"],
                    "actor": f"worker:{worker_id}",
                    "payload": dict(event_payload or {}),
                    "created_at": now,
                }
            )

            if retry_record is not None:
                self._retry_seq += 1
                self.retries.append(
                    {
                        "retry_id": self._retry_seq,
                        "task_id": task_id,
                        "attempt_number": int(retry_record["attempt_number"]),
                        "worker_id": worker_id,
                        "retry_kind": retry_record["retry_kind"],
                        "failure_type": retry_record["failure_type"],
                        "error_message": retry_record["error_message"],
                        "backoff_seconds": retry_record.get("backoff_seconds"),
                        "next_retry_at": retry_record.get("next_retry_at"),
                        "created_at": now,
                    }
                )

            if draft_payload is not None:
                new_ver = int(row.get("draft_audit_version") or 0) + 1
                row["draft_audit_version"] = new_ver
                dedupe = f"draft_audit:{task_id}:{draft_payload['draft_id']}:v{new_ver}"
                if dedupe not in self._dedupe_keys:
                    self._dedupe_keys.add(dedupe)
                    ev_id = str(uuid.uuid4())
                    self.outbox[ev_id] = {
                        "event_id": ev_id,
                        "task_id": task_id,
                        "user_id": row.get("user_id"),
                        "event_type": "draft.audit_upsert",
                        "destination": DRAFT_AUDIT_DESTINATION,
                        "aggregate_key": draft_payload["draft_id"],
                        "aggregate_version": new_ver,
                        "dedupe_key": dedupe,
                        "payload": {**draft_payload, "audit_version": new_ver},
                        "status": "pending",
                        "attempt_count": 0,
                        "max_attempts": 5,
                        "next_attempt_at": now,
                        "locked_by": None,
                        "lease_token": None,
                        "locked_at": None,
                        "lease_expires_at": None,
                        "last_error": None,
                        "delivered_at": None,
                        "created_at": now,
                        "updated_at": now,
                    }

            bus_dedupe = f"event_bus:{event_type}:{task_id}:{lease_token}"
            if bus_dedupe not in self._dedupe_keys:
                self._dedupe_keys.add(bus_dedupe)
                bus_id = str(uuid.uuid4())
                self.outbox[bus_id] = {
                    "event_id": bus_id,
                    "task_id": task_id,
                    "user_id": row.get("user_id"),
                    "event_type": event_type,
                    "destination": EVENT_BUS_DESTINATION,
                    "aggregate_key": task_id,
                    "aggregate_version": int(row.get("attempt_count") or 0),
                    "dedupe_key": bus_dedupe,
                    "payload": {"task_id": task_id, "status": updates["status"]},
                    "status": "pending",
                    "attempt_count": 0,
                    "max_attempts": 5,
                    "next_attempt_at": now,
                    "locked_by": None,
                    "lease_token": None,
                    "locked_at": None,
                    "lease_expires_at": None,
                    "last_error": None,
                    "delivered_at": None,
                    "created_at": now,
                    "updated_at": now,
                }
            return True

    # ---- OutboxStore protocol methods ----

    def recover_expired(self, destination: str = DRAFT_AUDIT_DESTINATION, max_batch: int = 50) -> int:
        with self._lock:
            now = self._now_fn()
            count = 0
            for ev in self.outbox.values():
                if count >= max_batch:
                    break
                if ev["destination"] != destination:
                    continue
                if ev["attempt_count"] < ev["max_attempts"]:
                    continue
                exp = datetime.fromisoformat(ev["lease_expires_at"]) if ev["lease_expires_at"] else None
                if (ev["status"] == "processing" and exp and exp <= now) or ev["status"] in ("pending", "failed"):
                    ev["status"] = "dead_letter"
                    ev["locked_by"] = None
                    ev["lease_token"] = None
                    ev["lease_expires_at"] = None
                    ev["last_error"] = ev["last_error"] or "Maximum outbox delivery attempts exhausted."
                    ev["updated_at"] = _iso(now)
                    count += 1
            return count

    def claim_events(
        self,
        worker_id: str,
        destination: str = DRAFT_AUDIT_DESTINATION,
        limit: int = 10,
        lease_seconds: int = 60,
    ) -> list[dict[str, Any]]:
        with self._lock:
            now = self._now_fn()
            picked: list[dict[str, Any]] = []
            for ev in sorted(self.outbox.values(), key=lambda e: (e["next_attempt_at"], e["created_at"])):
                if len(picked) >= limit:
                    break
                if ev["destination"] != destination:
                    continue
                if ev["attempt_count"] >= ev["max_attempts"]:
                    continue
                due = datetime.fromisoformat(ev["next_attempt_at"]) <= now
                exp = datetime.fromisoformat(ev["lease_expires_at"]) if ev["lease_expires_at"] else None
                if (ev["status"] in ("pending", "failed") and due) or (ev["status"] == "processing" and exp and exp <= now):
                    ev["status"] = "processing"
                    ev["locked_by"] = worker_id
                    ev["lease_token"] = str(uuid.uuid4())
                    ev["locked_at"] = _iso(now)
                    ev["lease_expires_at"] = _iso(now + timedelta(seconds=lease_seconds))
                    ev["attempt_count"] += 1
                    ev["updated_at"] = _iso(now)
                    picked.append(dict(ev))
            return picked

    def apply_draft_audit(self, event_id: str, worker_id: str, lease_token: str) -> bool:
        with self._lock:
            ev = self.outbox.get(event_id)
            if (
                not ev
                or ev["destination"] != DRAFT_AUDIT_DESTINATION
                or ev["locked_by"] != worker_id
                or ev["lease_token"] != lease_token
                or ev["status"] != "processing"
            ):
                return False
            payload = ev["payload"]
            draft_id = payload["draft_id"]
            incoming_ver = max(int(ev["aggregate_version"]), int(payload.get("audit_version") or 0))
            incoming_status = payload.get("status", "pending_approval")
            existing = self.drafts.get(draft_id)
            if existing is None:
                self.drafts[draft_id] = {
                    "draft_id": draft_id,
                    "task_id": ev["task_id"],
                    "recipients": list(payload.get("recipients") or []),
                    "subject": payload.get("subject", ""),
                    "body": payload.get("body", ""),
                    "status": incoming_status,
                    "note": payload.get("note"),
                    "audit_version": incoming_ver,
                    "created_at": payload.get("created_at") or _iso(self._now_fn()),
                    "updated_at": payload.get("updated_at") or _iso(self._now_fn()),
                }
            else:
                cur_ver = int(existing.get("audit_version") or 0)
                if incoming_ver > cur_ver or (
                    incoming_ver == cur_ver
                    and incoming_status == existing["status"]
                    and existing["status"] == "pending_approval"
                ):
                    existing["status"] = incoming_status
                    if payload.get("note") is not None:
                        existing["note"] = payload["note"]
                    existing["audit_version"] = incoming_ver
                    existing["updated_at"] = payload.get("updated_at") or _iso(self._now_fn())
            ev["status"] = "delivered"
            ev["delivered_at"] = _iso(self._now_fn())
            ev["locked_by"] = None
            ev["lease_token"] = None
            ev["lease_expires_at"] = None
            ev["last_error"] = None
            ev["updated_at"] = _iso(self._now_fn())
            return True

    def fail_event(
        self,
        event_id: str,
        worker_id: str,
        lease_token: str,
        error: str,
        backoff_seconds: float,
    ) -> str | None:
        with self._lock:
            ev = self.outbox.get(event_id)
            if (
                not ev
                or ev["locked_by"] != worker_id
                or ev["lease_token"] != lease_token
                or ev["status"] != "processing"
            ):
                return None
            now = self._now_fn()
            next_status = "dead_letter" if ev["attempt_count"] >= ev["max_attempts"] else "failed"
            ev["status"] = next_status
            ev["locked_by"] = None
            ev["lease_token"] = None
            ev["lease_expires_at"] = None
            ev["last_error"] = error
            if next_status == "failed":
                ev["next_attempt_at"] = _iso(now + timedelta(seconds=backoff_seconds))
            ev["updated_at"] = _iso(now)
            return next_status

    # ---- Paginated reads for API tests ----

    def list_page(self, limit=30, user_id=None, status=None, cursor=None):
        rows = [
            dict(r)
            for r in self.tasks.values()
            if (not user_id or r.get("user_id") == user_id)
            and (not status or r.get("status") == status)
        ]
        rows.sort(key=lambda r: (r["created_at"], r["task_id"]), reverse=True)
        if cursor:
            c_ts, c_id = decode_task_cursor(cursor)
            rows = [r for r in rows if (r["created_at"], r["task_id"]) < (c_ts, c_id)]
        has_more = len(rows) > limit
        items = rows[:limit]
        next_cursor = encode_task_cursor(items[-1]["created_at"], items[-1]["task_id"]) if (has_more and items) else None
        return items, next_cursor, has_more

    def list_task_events(self, task_id, limit=50, cursor=None):
        rows = [dict(e) for e in self.events if e["task_id"] == task_id]
        rows.sort(key=lambda e: (e["created_at"], e["event_id"]))
        if cursor:
            c_ts, c_id = decode_event_cursor(cursor)
            rows = [e for e in rows if (e["created_at"], e["event_id"]) > (c_ts, c_id)]
        has_more = len(rows) > limit
        items = rows[:limit]
        next_cursor = encode_event_cursor(items[-1]["created_at"], items[-1]["event_id"]) if (has_more and items) else None
        return items, next_cursor, has_more

    def list_execution_logs(self, task_id, limit=50, cursor=None):
        rows = [dict(l) for l in self.logs if l["task_id"] == task_id]
        rows.sort(key=lambda l: l["log_id"])
        if cursor:
            from app.tasks.pagination import decode_int_cursor
            last_id = decode_int_cursor(cursor, key="log_id")
            rows = [l for l in rows if l["log_id"] > last_id]
        has_more = len(rows) > limit
        items = rows[:limit]
        from app.tasks.pagination import encode_id_cursor
        next_cursor = encode_id_cursor("log_id", items[-1]["log_id"]) if (has_more and items) else None
        return items, next_cursor, has_more

    def list_retry_history(self, task_id, limit=50, cursor=None):
        rows = [dict(r) for r in self.retries if r["task_id"] == task_id]
        rows.sort(key=lambda r: r["retry_id"])
        if cursor:
            from app.tasks.pagination import decode_int_cursor
            last_id = decode_int_cursor(cursor, key="retry_id")
            rows = [r for r in rows if r["retry_id"] > last_id]
        has_more = len(rows) > limit
        items = rows[:limit]
        from app.tasks.pagination import encode_id_cursor
        next_cursor = encode_id_cursor("retry_id", items[-1]["retry_id"]) if (has_more and items) else None
        return items, next_cursor, has_more


def _make_task(task_id: str, user_id: str = "user-a", created_at: str | None = None, **extra) -> dict[str, Any]:
    ts = created_at or _iso()
    doc = {
        "task_id": task_id,
        "session_id": f"sess_{task_id}",
        "user_id": user_id,
        "prompt": f"Prompt for {task_id}",
        "status": "queued",
        "plan": [],
        "steps": [],
        "tool_calls": [],
        "pending_draft": None,
        "result": None,
        "error": None,
        "step_count": 0,
        "max_steps": 8,
        "attempt_count": 0,
        "max_attempts": 3,
        "draft_audit_version": 0,
        "worker_id": None,
        "lease_token": None,
        "lease_expires_at": None,
        "heartbeat_at": None,
        "next_retry_at": None,
        "failure_type": None,
        "last_error": None,
        "pending_decision": None,
        "approval_note": None,
        "queued_at": ts,
        "started_at": None,
        "completed_at": None,
        "cancelled_at": None,
        "created_at": ts,
        "updated_at": ts,
    }
    doc.update(extra)
    return doc


# ---------- 1. Original missing-audit-row 5-step failure scenario ----------


def test_missing_initial_email_draft_reconstructed_from_outbox_after_reject_crash():
    store = InMemoryOutboxAndAuditStore()
    store.tasks["t_gap"] = _make_task("t_gap")

    draft_v1 = {
        "draft_id": "draft_gap",
        "task_id": "t_gap",
        "recipients": ["aarav.demo@example.com"],
        "subject": "Interview Invite",
        "body": "Hello Aarav, please confirm your slot. Reply to opt out.",
        "status": "pending_approval",
        "note": None,
        "created_at": _iso(),
        "updated_at": _iso(),
    }

    # 1. Task pauses at awaiting_approval -> atomic commit records outbox v1 (email_drafts still EMPTY!).
    q = InMemoryLeaseQueue(store.tasks)
    c1 = q.claim_next("w1", 60)
    assert c1 is not None
    assert store.commit_task_transition_atomic(
        task_id="t_gap",
        worker_id="w1",
        lease_token=c1["lease_token"],
        updates={"status": "awaiting_approval", "pending_draft": draft_v1},
        event_type="task.awaiting_approval",
        draft_payload=draft_v1,
    )
    # Simulate initial email_drafts upsert never ran / failed!
    assert "draft_gap" not in store.drafts

    # 2. User rejects -> tasks.status='queued', pending_decision='rejected'.
    store.tasks["t_gap"]["status"] = "queued"
    store.tasks["t_gap"]["pending_decision"] = "rejected"
    store.tasks["t_gap"]["approval_note"] = "Tone too formal"

    # 3. Worker 2 resumes, clears tasks.pending_draft=NULL, commits rejected outbox v2,
    #    and crashes BEFORE draining the outbox!
    c2 = q.claim_next("w2", 60)
    assert c2 is not None
    draft_v2 = {**draft_v1, "status": "rejected", "note": "Tone too formal", "updated_at": _iso()}
    assert store.commit_task_transition_atomic(
        task_id="t_gap",
        worker_id="w2",
        lease_token=c2["lease_token"],
        updates={"status": "rejected", "pending_draft": None},
        event_type="task.rejected",
        draft_payload=draft_v2,
    )
    assert store.tasks["t_gap"]["pending_draft"] is None
    assert "draft_gap" not in store.drafts  # Still completely missing from email_drafts!

    # 4. Restarted Worker 3 runs OutboxProcessor (zero RAM shared!).
    proc = OutboxProcessor(store=store, worker_id="w3")
    stats = proc.process_once()
    assert stats["delivered"] == 2  # Both v1 and v2 delivered!

    # 5. email_drafts is completely reconstructed with final rejected status + note!
    assert "draft_gap" in store.drafts
    assert store.drafts["draft_gap"]["status"] == "rejected"
    assert store.drafts["draft_gap"]["note"] == "Tone too formal"
    assert store.drafts["draft_gap"]["recipients"] == ["aarav.demo@example.com"]
    assert store.drafts["draft_gap"]["audit_version"] == 2


# ---------- 2. Out-of-order draft events & destination isolation ----------


def test_out_of_order_draft_events_never_downgrade_and_event_bus_untouched():
    store = InMemoryOutboxAndAuditStore()
    store.tasks["t_ord"] = _make_task("t_ord")
    q = InMemoryLeaseQueue(store.tasks)

    draft_v1 = {
        "draft_id": "d_ord",
        "task_id": "t_ord",
        "recipients": ["a@example.com"],
        "subject": "Subj",
        "body": "Body text long enough.",
        "status": "pending_approval",
        "note": None,
        "created_at": _iso(),
        "updated_at": _iso(),
    }
    c1 = q.claim_next("w1", 60)
    store.commit_task_transition_atomic(
        "t_ord", "w1", c1["lease_token"], {"status": "awaiting_approval", "pending_draft": draft_v1},
        "task.awaiting_approval", draft_payload=draft_v1,
    )
    store.tasks["t_ord"]["status"] = "queued"
    c2 = q.claim_next("w1", 60)
    draft_v2 = {**draft_v1, "status": "rejected", "note": "No thanks"}
    store.commit_task_transition_atomic(
        "t_ord", "w1", c2["lease_token"], {"status": "rejected", "pending_draft": None},
        "task.rejected", draft_payload=draft_v2,
    )

    # Deliver v2 FIRST, then stale v1 SECOND!
    v1_ev = next(e for e in store.outbox.values() if e["destination"] == DRAFT_AUDIT_DESTINATION and e["aggregate_version"] == 1)
    v2_ev = next(e for e in store.outbox.values() if e["destination"] == DRAFT_AUDIT_DESTINATION and e["aggregate_version"] == 2)
    v1_ev["next_attempt_at"] = _iso(_now() + timedelta(minutes=5))  # Delay v1

    proc = OutboxProcessor(store=store, worker_id="w_outbox")
    assert proc.process_once()["delivered"] == 1
    assert store.drafts["d_ord"]["status"] == "rejected"
    assert store.drafts["d_ord"]["audit_version"] == 2

    # Now v1 becomes due and is delivered out-of-order.
    v1_ev["next_attempt_at"] = _iso(_now() - timedelta(seconds=1))
    assert proc.process_once()["delivered"] == 1
    # Monotonic audit_version prevents regression!
    assert store.drafts["d_ord"]["status"] == "rejected"
    assert store.drafts["d_ord"]["audit_version"] == 2

    # event_bus outbox rows remain completely untouched (pending, attempt_count=0)!
    bus_rows = [e for e in store.outbox.values() if e["destination"] == EVENT_BUS_DESTINATION]
    assert len(bus_rows) == 2
    assert all(e["status"] == "pending" and e["attempt_count"] == 0 for e in bus_rows)


# ---------- 3. Transactional rollback on stale worker lease ----------


def test_atomic_commit_rolls_back_all_audit_rows_when_fence_fails():
    store = InMemoryOutboxAndAuditStore()
    store.tasks["t_fence"] = _make_task("t_fence")
    q = InMemoryLeaseQueue(store.tasks)
    claimed = q.claim_next("w1", 60)

    # Another worker reclaims the task first.
    store.tasks["t_fence"]["worker_id"] = "w2"
    store.tasks["t_fence"]["lease_token"] = str(uuid.uuid4())

    committed = store.commit_task_transition_atomic(
        task_id="t_fence",
        worker_id="w1",
        lease_token=claimed["lease_token"],
        updates={"status": "completed", "result": "stale"},
        event_type="task.completed",
        draft_payload={"draft_id": "d_stale", "task_id": "t_fence", "recipients": [], "subject": "", "body": "", "status": "approved"},
        retry_record={"attempt_number": 1, "retry_kind": "terminal", "failure_type": "transient", "error_message": "stale"},
    )
    assert committed is False
    assert store.events == []
    assert store.retries == []
    assert store.outbox == {}


# ---------- 4. Outbox lease token fencing, expired recovery, and dead_letter ----------


def test_outbox_stale_lease_token_expired_recovery_and_dead_letter():
    now_box = [_now()]
    store = InMemoryOutboxAndAuditStore(now_fn=lambda: now_box[0])
    store.tasks["t_dlq"] = _make_task("t_dlq")
    ev_id = str(uuid.uuid4())
    store.outbox[ev_id] = {
        "event_id": ev_id,
        "task_id": "t_dlq",
        "user_id": "user-a",
        "event_type": "draft.audit_upsert",
        "destination": DRAFT_AUDIT_DESTINATION,
        "aggregate_key": "d_dlq",
        "aggregate_version": 1,
        "dedupe_key": "dk1",
        "payload": {"draft_id": "d_dlq", "recipients": ["a@example.com"], "subject": "S", "body": "Body text."},
        "status": "pending",
        "attempt_count": 0,
        "max_attempts": 2,
        "next_attempt_at": _iso(now_box[0]),
        "locked_by": None,
        "lease_token": None,
        "locked_at": None,
        "lease_expires_at": None,
        "last_error": None,
        "delivered_at": None,
        "created_at": _iso(now_box[0]),
        "updated_at": _iso(now_box[0]),
    }

    # Worker 1 claims attempt 1/2.
    c1 = store.claim_events("w1", DRAFT_AUDIT_DESTINATION, limit=1, lease_seconds=30)
    assert len(c1) == 1
    tok1 = c1[0]["lease_token"]

    # Lease expires -> Worker 2 reclaims attempt 2/2 with a NEW lease token.
    now_box[0] += timedelta(seconds=31)
    c2 = store.claim_events("w2", DRAFT_AUDIT_DESTINATION, limit=1, lease_seconds=30)
    assert len(c2) == 1
    tok2 = c2[0]["lease_token"]
    assert tok2 != tok1

    # Stale Worker 1 ack & fail MUST be rejected!
    assert store.apply_draft_audit(ev_id, "w1", tok1) is False
    assert store.fail_event(ev_id, "w1", tok1, "stale err", 5.0) is None

    # Worker 2 fails on final attempt -> moves directly to dead_letter!
    assert store.fail_event(ev_id, "w2", tok2, "boom", 5.0) == "dead_letter"
    assert store.outbox[ev_id]["status"] == "dead_letter"
    assert store.outbox[ev_id]["last_error"] == "boom"


def test_outbox_expired_exhausted_event_recovered_to_dead_letter():
    now_box = [_now()]
    store = InMemoryOutboxAndAuditStore(now_fn=lambda: now_box[0])
    store.tasks["t_exp"] = _make_task("t_exp")
    ev_id = str(uuid.uuid4())
    store.outbox[ev_id] = {
        "event_id": ev_id,
        "task_id": "t_exp",
        "user_id": "user-a",
        "event_type": "draft.audit_upsert",
        "destination": DRAFT_AUDIT_DESTINATION,
        "aggregate_key": "d_exp",
        "aggregate_version": 1,
        "dedupe_key": "dk_exp",
        "payload": {"draft_id": "d_exp"},
        "status": "processing",
        "attempt_count": 5,
        "max_attempts": 5,
        "next_attempt_at": _iso(now_box[0]),
        "locked_by": "crashed-worker",
        "lease_token": str(uuid.uuid4()),
        "locked_at": _iso(now_box[0] - timedelta(seconds=120)),
        "lease_expires_at": _iso(now_box[0] - timedelta(seconds=10)),
        "last_error": None,
        "delivered_at": None,
        "created_at": _iso(now_box[0]),
        "updated_at": _iso(now_box[0]),
    }

    assert store.recover_expired(DRAFT_AUDIT_DESTINATION) == 1
    assert store.outbox[ev_id]["status"] == "dead_letter"
    assert store.outbox[ev_id]["lease_token"] is None


# ---------- 5. Worker atomic retry history (graceful shutdown excluded) ----------


def test_retry_history_records_only_actual_failures_not_graceful_shutdown():
    store = InMemoryOutboxAndAuditStore()
    store.tasks["t_r"] = _make_task("t_r", max_attempts=3)
    q = InMemoryLeaseQueue(store.tasks)
    proc = OutboxProcessor(store=store, worker_id="w1")

    class FailingLLMRunner:
        def execute_claimed_task(self, _doc, guard=None):
            raise ConnectionError("Ollama unreachable")

    worker = TaskWorker(
        queue=q,
        repository=store,  # type: ignore[arg-type]
        runner=FailingLLMRunner(),  # type: ignore[arg-type]
        worker_id="w1",
        outbox_processor=proc,
        use_atomic_commit=True,
    )
    assert worker.run_once() == "retrying"
    assert len(store.retries) == 1
    assert store.retries[0]["retry_kind"] == "automatic"
    assert store.retries[0]["failure_type"] == "transient"
    assert store.retries[0]["backoff_seconds"] > 0

    # Graceful shutdown release MUST NOT add a row to task_retry_history!
    store.tasks["t_r"]["next_retry_at"] = None
    shutdown_ev = threading.Event()

    class GracefulRunner:
        def execute_claimed_task(self, _doc, guard=None):
            shutdown_ev.set()
            while not guard.is_aborted:
                threading.Event().wait(0.01)
            guard.check()

    worker2 = TaskWorker(
        queue=q,
        repository=store,  # type: ignore[arg-type]
        runner=GracefulRunner(),  # type: ignore[arg-type]
        worker_id="w2",
        shutdown_event=shutdown_ev,
        shutdown_grace_seconds=0.05,
        drain_seconds=1.0,
        use_atomic_commit=True,
    )
    assert worker2.run_once() == "released"
    assert len(store.retries) == 1  # Still 1 — graceful shutdown NOT counted!


# ---------- 6. Keyset pagination, tie-breaking, audit endpoints & ownership ----------


def test_keyset_pagination_and_owner_scoped_audit_endpoints():
    store = InMemoryOutboxAndAuditStore()
    same_ts = "2026-12-30T10:00:00+00:00"
    for tid in ("task_01", "task_02", "task_03", "task_04"):
        store.tasks[tid] = _make_task(tid, user_id="user-a", created_at=same_ts)
    store.tasks["task_other"] = _make_task("task_other", user_id="user-b", created_at=same_ts)

    # Seed events, logs, and retries for task_04.
    for i in range(3):
        store.events.append(
            {
                "event_id": f"00000000-0000-0000-0000-00000000000{i}",
                "task_id": "task_04",
                "user_id": "user-a",
                "event_type": f"task.step_{i}",
                "from_status": "queued",
                "to_status": "running",
                "actor": "worker:w1",
                "payload": {},
                "created_at": f"2026-12-30T10:00:0{i}+00:00",
            }
        )
        store.append_execution_log("task_04", "info", "worker", f"msg {i}", attempt_number=1, worker_id="w1")
    store.retries.append(
        {
            "retry_id": 1,
            "task_id": "task_04",
            "attempt_number": 1,
            "worker_id": "w1",
            "retry_kind": "automatic",
            "failure_type": "transient",
            "error_message": "temp err",
            "backoff_seconds": 5.0,
            "next_retry_at": same_ts,
            "created_at": same_ts,
        }
    )

    runner = TaskRunner(enable_checkpointer=False)
    runner._repo = store  # type: ignore[assignment]
    app = create_app(runner_override=runner)
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-a", email="a@example.com")
    client = TestClient(app)

    # Backward-compatible GET /tasks with pagination headers.
    r_p1 = client.get("/tasks?limit=2")
    assert r_p1.status_code == 200
    assert [t["task_id"] for t in r_p1.json()] == ["task_04", "task_03"]
    assert r_p1.headers.get("X-Has-More") == "true"
    c1 = r_p1.headers.get("X-Next-Cursor")
    assert c1

    r_p2 = client.get(f"/tasks?limit=2&cursor={c1}")
    assert r_p2.status_code == 200
    assert [t["task_id"] for t in r_p2.json()] == ["task_02", "task_01"]
    assert r_p2.headers.get("X-Has-More") == "false"

    # New GET /tasks/page structured envelope.
    page = client.get("/tasks/page?limit=2").json()
    assert [t["task_id"] for t in page["items"]] == ["task_04", "task_03"]
    assert page["has_more"] is True
    assert page["next_cursor"]

    # Malformed cursor rejected with 422.
    assert client.get("/tasks/page?cursor=not-valid-base64!!!").status_code == 422
    assert client.get("/tasks/task_04/events?cursor=bad").status_code == 422
    assert client.get("/tasks/task_04/logs?cursor=bad").status_code == 422
    assert client.get("/tasks/task_04/retries?cursor=bad").status_code == 422

    # Paginated owner-scoped audit endpoints.
    ev_p1 = client.get("/tasks/task_04/events?limit=2").json()
    assert len(ev_p1["items"]) == 2
    assert ev_p1["has_more"] is True
    ev_p2 = client.get(f"/tasks/task_04/events?limit=2&cursor={ev_p1['next_cursor']}").json()
    assert len(ev_p2["items"]) == 1
    assert ev_p2["has_more"] is False

    log_p1 = client.get("/tasks/task_04/logs?limit=2").json()
    assert len(log_p1["items"]) == 2
    assert log_p1["has_more"] is True
    log_p2 = client.get(f"/tasks/task_04/logs?limit=2&cursor={log_p1['next_cursor']}").json()
    assert len(log_p2["items"]) == 1

    retries = client.get("/tasks/task_04/retries").json()
    assert len(retries["items"]) == 1
    assert retries["items"][0]["retry_kind"] == "automatic"

    # Cross-user isolation: User B gets 404 on User A's audit endpoints.
    app.dependency_overrides[get_current_user] = lambda: AuthUser(id="user-b", email="b@example.com")
    assert client.get("/tasks/task_04/events").status_code == 404
    assert client.get("/tasks/task_04/logs").status_code == 404
    assert client.get("/tasks/task_04/retries").status_code == 404


# ---------- 7. Migration 004 SQL security & retention static checks ----------


def test_migration_004_sql_security_and_retention_policies():
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    schema_sql = (migrations_dir / "004_events_logs_outbox.up.sql").read_text(encoding="utf-8")
    rpc_sql = (migrations_dir / "004_events_outbox_rpc.up.sql").read_text(encoding="utf-8")
    readme_sql = (migrations_dir / "README.md").read_text(encoding="utf-8")

    # Audit tables MUST use ON DELETE RESTRICT; diagnostic logs use CASCADE.
    schema_code = "\n".join(line for line in schema_sql.splitlines() if not line.lstrip().startswith("--"))
    assert "REFERENCES public.tasks(task_id) ON DELETE RESTRICT" in schema_code
    assert schema_code.count("ON DELETE RESTRICT") == 3
    assert schema_code.count("ON DELETE CASCADE") == 1
    assert "ENABLE ROW LEVEL SECURITY" in schema_code
    assert "audit_version" in schema_code
    assert "draft_audit_version" in schema_code
    assert "lease_token" in schema_code
    assert "internal_draft_audit" in schema_code
    assert "event_bus" in schema_code

    rpc_code = "\n".join(line for line in rpc_sql.splitlines() if not line.lstrip().startswith("--"))
    assert rpc_code.count("SECURITY DEFINER") == 9
    assert rpc_code.count("SET search_path = public, pg_temp") == 9
    assert rpc_code.count("REVOKE ALL ON FUNCTION") == 9
    assert rpc_code.count("TO service_role;") == 9
    assert "pg_catalog.greatest(" not in rpc_code.lower()
    assert "pg_catalog.least(" not in rpc_code.lower()
    assert "pg_catalog.left(" not in rpc_code.lower()
    assert "004_events_outbox_rpc.up.sql" in readme_sql
