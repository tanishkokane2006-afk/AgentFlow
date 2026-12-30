from __future__ import annotations

import logging
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from postgrest.exceptions import APIError

from app.agent.graph import AGENT_SYSTEM_PROMPT, build_agent_graph
from app.config import settings
from app.db import DatabaseError, get_db, serialize_doc, utc_now_iso
from app.tasks.fencing import ExecutionAbortError, ExecutionGuard, FencedCheckpointer
from app.tasks.repository import TaskRepository
from app.tasks.retry_policy import classify_failure
from app.tasks.state_machine import (
    CANCELLABLE_STATUSES,
    RETRYABLE_STATUSES,
    can_transition,
    validate_transition,
)

logger = logging.getLogger(__name__)


class TaskRunner:
    """Orchestrates task lifecycle, session memory, saved LangGraph checkpoints, and Supabase persistence."""

    def __init__(
        self,
        llm_factory: Callable[[list | None], Any] | None = None,
        checkpoint_db_path: Path | str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        enable_checkpointer: bool = True,
        use_atomic_rpcs: bool = False,
    ) -> None:
        self._llm_factory = llm_factory
        self.use_atomic_rpcs = use_atomic_rpcs
        self._sqlite_conn: sqlite3.Connection | None = None
        self.checkpointer: BaseCheckpointSaver | None = None
        self.graph: Any = None

        if enable_checkpointer or checkpointer is not None:
            if checkpointer is not None:
                self.checkpointer = checkpointer
            else:
                db_path = (
                    Path(checkpoint_db_path)
                    if checkpoint_db_path is not None
                    else settings.checkpoint_db_path
                )
                db_path.parent.mkdir(parents=True, exist_ok=True)
                self._sqlite_conn = sqlite3.connect(str(db_path), check_same_thread=False)
                saver = SqliteSaver(self._sqlite_conn)
                saver.setup()
                self.checkpointer = saver
            self.graph = build_agent_graph(checkpointer=self.checkpointer, llm_factory=llm_factory)

        # Resolve get_db dynamically so monkeypatching app.agent.runner.get_db in tests works.
        self._repo = TaskRepository(db_provider=lambda: get_db())

    def close(self) -> None:
        if self._sqlite_conn is not None:
            self._sqlite_conn.close()
            self._sqlite_conn = None

    def _build_session_memory_context(self, session_id: str, user_id: str | None = None) -> str:
        """Load recent tasks in the same session from Supabase as lightweight conversation memory."""
        try:
            db = get_db()
            q = (
                db.table("tasks")
                .select("prompt,status,result,created_at")
                .eq("session_id", session_id)
                .in_("status", ["completed", "rejected"])
            )
            if user_id:
                q = q.eq("user_id", user_id)
            resp = q.order("created_at", desc=True).limit(3).execute()
            recent = list(resp.data or [])
            if not recent:
                return ""
            recent.reverse()
            lines = ["Recent conversation memory for this session:"]
            for idx, item in enumerate(recent, start=1):
                res_snip = (item.get("result") or "").replace("\n", " ")[:220]
                lines.append(f"{idx}. User: {item.get('prompt', '')} -> [{item.get('status')}] {res_snip}")
            return "\n".join(lines)
        except (DatabaseError, APIError, httpx.HTTPError, RuntimeError):
            return ""

    def _persist_task(self, doc: dict[str, Any]) -> dict[str, Any]:
        db = get_db()
        db.table("tasks").upsert(doc, on_conflict="task_id").execute()
        return doc

    def _persist_draft(self, draft: dict[str, Any] | None) -> None:
        if not draft:
            return
        try:
            db = get_db()
            db.table("email_drafts").upsert(draft, on_conflict="draft_id").execute()
        except (DatabaseError, APIError, httpx.HTTPError, RuntimeError) as exc:
            logger.warning("Failed to persist email draft %s: %s", draft.get("draft_id"), type(exc).__name__)

    def _snapshot_to_task_doc(
        self,
        base: dict[str, Any],
        output_state: dict[str, Any],
        interrupted: bool,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        pending_draft = output_state.get("pending_draft")
        if interrupted and pending_draft:
            status = "awaiting_approval"
            result = None
            error = None
        else:
            status = output_state.get("status") or ("failed" if output_state.get("error") else "completed")
            result = output_state.get("final_response")
            error = output_state.get("error")

        doc = {
            "task_id": base["task_id"],
            "session_id": base["session_id"],
            "user_id": base.get("user_id"),
            "prompt": base["prompt"],
            "status": status,
            "plan": output_state.get("plan") or [],
            "steps": output_state.get("steps") or [],
            "tool_calls": output_state.get("tool_calls") or [],
            "pending_draft": pending_draft,
            "result": result,
            "error": error,
            "step_count": int(output_state.get("step_count") or 0),
            "max_steps": int(output_state.get("max_steps") or settings.agent_max_steps),
            "created_at": base["created_at"],
            "updated_at": now,
        }
        return doc

    def submit_task(
        self,
        prompt: str,
        session_id: str | None = None,
        user_id: str | None = None,
        idempotency_key: str | None = None,
        max_attempts: int = 3,
    ) -> tuple[dict[str, Any], bool]:
        """Persist a new task as PENDING, transition it to QUEUED, and return (task_doc, is_replay).

        When use_atomic_rpcs=True, delegates strictly to create_task_with_outbox RPC and
        NEVER falls back to REST if the RPC fails.
        """
        if self.use_atomic_rpcs:
            task_id = f"task_{uuid.uuid4().hex[:12]}"
            sess_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
            return self._repo.create_task_with_outbox_atomic(
                task_id=task_id,
                session_id=sess_id,
                user_id=user_id,
                prompt=prompt,
                max_steps=settings.agent_max_steps,
                max_attempts=max(1, int(max_attempts)),
                idempotency_key=idempotency_key,
            )

        if idempotency_key and user_id:
            existing = self._repo.find_by_idempotency_key(user_id=user_id, idempotency_key=idempotency_key)
            if existing is not None:
                return existing, True

        task_id = f"task_{uuid.uuid4().hex[:12]}"
        sess_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()

        base = {
            "task_id": task_id,
            "session_id": sess_id,
            "user_id": user_id,
            "prompt": prompt,
            "status": "pending",
            "plan": [],
            "steps": [],
            "tool_calls": [],
            "pending_draft": None,
            "result": None,
            "error": None,
            "step_count": 0,
            "max_steps": settings.agent_max_steps,
            "idempotency_key": idempotency_key,
            "attempt_count": 0,
            "max_attempts": max(1, int(max_attempts)),
            "queued_at": None,
            "started_at": None,
            "completed_at": None,
            "cancelled_at": None,
            "pending_decision": None,
            "approval_note": None,
            "approval_decided_at": None,
            "approval_decided_by": None,
            "approval_idempotency_key": None,
            "created_at": now,
            "updated_at": now,
        }

        try:
            created = self._repo.create(base)
        except Exception as exc:
            if idempotency_key and user_id and TaskRepository.is_unique_violation(exc):
                existing = self._repo.find_by_idempotency_key(user_id=user_id, idempotency_key=idempotency_key)
                if existing is not None:
                    return existing, True
            raise

        validate_transition(created["status"], "queued")
        queued_at = utc_now_iso()
        queued = self._repo.update(
            task_id=task_id,
            updates={
                "status": "queued",
                "queued_at": queued_at,
                "updated_at": queued_at,
            },
            expected_status="pending",
            user_id=user_id,
        )
        if queued is None:
            latest = self._repo.get(task_id, user_id=user_id)
            return (latest or {**created, "status": "queued", "queued_at": queued_at, "updated_at": queued_at}), False
        return queued, False

    def cancel_task(
        self,
        task_id: str,
        user_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Cancel a non-terminal task owned by user_id."""
        if self.use_atomic_rpcs:
            return self._repo.cancel_task_atomic(task_id=task_id, user_id=user_id)

        existing = self._repo.get(task_id, user_id=user_id)
        if not existing:
            return "not_found", None
        current_status = str(existing.get("status") or "")
        if current_status not in CANCELLABLE_STATUSES or not can_transition(current_status, "cancelled"):
            return "invalid_state", existing

        now = utc_now_iso()
        updated = self._repo.update(
            task_id=task_id,
            updates={
                "status": "cancelled",
                "cancelled_at": now,
                "updated_at": now,
            },
            expected_status=current_status,
            user_id=user_id,
        )
        if updated is None:
            latest = self._repo.get(task_id, user_id=user_id)
            return ("not_found", None) if not latest else ("invalid_state", latest)
        return "ok", updated

    def retry_task(
        self,
        task_id: str,
        user_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Re-queue a failed or cancelled task owned by user_id."""
        if self.use_atomic_rpcs:
            return self._repo.retry_task_atomic(task_id=task_id, user_id=user_id)

        existing = self._repo.get(task_id, user_id=user_id)
        if not existing:
            return "not_found", None
        current_status = str(existing.get("status") or "")
        if current_status not in RETRYABLE_STATUSES or not can_transition(current_status, "queued"):
            return "invalid_state", existing

        # Do not silently resume an old human approval/rejection decision after cancellation.
        if current_status == "cancelled" and existing.get("pending_decision") is not None:
            return "approval_retry_blocked", existing

        validate_transition(current_status, "queued")
        now = utc_now_iso()
        # Preserve historical attempt_count while granting at least one fresh attempt on manual retry.
        current_attempts = int(existing.get("attempt_count") or 0)
        current_max = int(existing.get("max_attempts") or settings.worker_max_attempts)
        new_max_attempts = max(current_max, current_attempts + 1)
        updated = self._repo.update(
            task_id=task_id,
            updates={
                "status": "queued",
                "error": None,
                "result": None,
                "failure_type": None,
                "last_error": None,
                "next_retry_at": None,
                "worker_id": None,
                "lease_token": None,
                "lease_expires_at": None,
                "heartbeat_at": None,
                "max_attempts": new_max_attempts,
                "queued_at": now,
                "cancelled_at": None,
                "completed_at": None,
                "updated_at": now,
            },
            expected_status=current_status,
            user_id=user_id,
        )
        if updated is None:
            latest = self._repo.get(task_id, user_id=user_id)
            return ("not_found", None) if not latest else ("invalid_state", latest)
        return "ok", updated

    def submit_approval_decision(
        self,
        task_id: str,
        decision: str,
        note: str | None = None,
        user_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Persist a human approval/rejection decision and enqueue worker checkpoint resume.

        Never opens or accesses SQLite checkpoints; the worker resumes thread_id = task_id.
        Returns one of: ('ok', doc), ('replay', doc), ('conflict', doc), ('invalid_state', doc), ('not_found', None).
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("Decision must be 'approved' or 'rejected'.")

        if self.use_atomic_rpcs:
            return self._repo.submit_task_approval_atomic(
                task_id=task_id,
                user_id=user_id,
                decision=decision,
                note=note,
                idempotency_key=idempotency_key,
                resume_attempts=settings.worker_max_attempts,
            )

        existing = self._repo.get(task_id, user_id=user_id)
        if not existing:
            return "not_found", None

        current_status = str(existing.get("status") or "")
        existing_decision = existing.get("pending_decision")
        existing_idem = existing.get("approval_idempotency_key")

        # Cancelled tasks must never report an approval replay or be resumed.
        if current_status == "cancelled":
            return "invalid_state", existing

        # Idempotency check by key or previously persisted decision.
        if idempotency_key and existing_idem == idempotency_key:
            if existing_decision == decision:
                return "replay", existing
            return "conflict", existing

        if existing_decision is not None:
            if existing_decision == decision:
                return "replay", existing
            return "conflict", existing

        # Legacy rows finalized synchronously before Phase 3 may lack pending_decision.
        if current_status == "rejected" and decision == "rejected":
            return "replay", existing
        if current_status == "completed" and decision == "approved" and existing.get("pending_draft"):
            return "replay", existing

        if current_status != "awaiting_approval" or not existing.get("pending_draft"):
            return "invalid_state", existing

        validate_transition(current_status, "queued")
        now = utc_now_iso()
        current_attempts = int(existing.get("attempt_count") or 0)
        current_max = int(existing.get("max_attempts") or settings.worker_max_attempts)
        new_max_attempts = max(current_max, current_attempts + settings.worker_max_attempts)

        updated = self._repo.update(
            task_id=task_id,
            updates={
                "status": "queued",
                "pending_decision": decision,
                "approval_note": note,
                "approval_decided_at": now,
                "approval_decided_by": user_id,
                "approval_idempotency_key": idempotency_key,
                "worker_id": None,
                "lease_token": None,
                "lease_expires_at": None,
                "heartbeat_at": None,
                "next_retry_at": None,
                "failure_type": None,
                "last_error": None,
                "error": None,
                "max_attempts": new_max_attempts,
                "queued_at": now,
                "updated_at": now,
            },
            expected_status="awaiting_approval",
            user_id=user_id,
            extra_eq={"pending_decision": None},
        )
        if updated is None:
            latest = self._repo.get(task_id, user_id=user_id)
            if not latest:
                return "not_found", None
            if latest.get("status") == "cancelled":
                return "invalid_state", latest
            if latest.get("pending_decision") == decision:
                return "replay", latest
            if latest.get("pending_decision") is not None:
                return "conflict", latest
            return "invalid_state", latest
        return "ok", updated

    def _build_resumed_draft_payload(
        self,
        draft_before: dict[str, Any] | None,
        decision: str,
        note: str | None,
        updated_doc: dict[str, Any],
    ) -> dict[str, Any] | None:
        if decision == "approved" and updated_doc.get("pending_draft"):
            return updated_doc["pending_draft"]
        if decision == "rejected" and draft_before:
            rejected_draft = dict(draft_before)
            rejected_draft["status"] = "rejected"
            rejected_draft["note"] = note
            rejected_draft["updated_at"] = utc_now_iso()
            return rejected_draft
        return None

    def _execute_approval_resume(
        self,
        task_doc: dict[str, Any],
        active_graph: Any,
        config: dict[str, Any],
        guard: ExecutionGuard | None,
    ) -> dict[str, Any]:
        """Resume an interrupted LangGraph checkpoint for thread_id = task_id.

        Never restarts the workflow from initial_state.
        """
        decision = str(task_doc.get("pending_decision") or "")
        note = task_doc.get("approval_note")
        draft_before = dict(task_doc["pending_draft"]) if task_doc.get("pending_draft") else None

        existing_snap = active_graph.get_state(config)
        has_values = bool(existing_snap and getattr(existing_snap, "values", None))
        has_next = bool(existing_snap and existing_snap.next)

        if not has_values and not has_next:
            msg = (
                "Approval checkpoint is missing for this task; cannot resume without restarting. "
                "Please submit a new task."
            )
            return {
                **task_doc,
                "status": "failed",
                "error": msg,
                "result": f"Task could not be completed: {msg}",
                "updated_at": utc_now_iso(),
            }

        # Crash recovery: resume already completed in SQLite right before Supabase update.
        invoke_input: Any = Command(resume={"decision": decision, "note": note})
        if has_values and not has_next:
            snap_vals = dict(existing_snap.values)
            snap_err = snap_vals.get("error")
            if snap_err and classify_failure(error_text=str(snap_err)) in ("transient", "timeout"):
                # Prior resume attempt hit a transient/timeout error that agent_node wrote as a
                # terminal checkpoint. Find the last error-free checkpoint so retry re-runs ONLY
                # the failed resume step (never restarting the workflow from scratch).
                resume_snap = None
                try:
                    for hist in active_graph.get_state_history(config):
                        nxt = tuple(getattr(hist, "next", None) or ())
                        h_vals = getattr(hist, "values", None) or {}
                        if h_vals.get("error"):
                            continue
                        if "agent" in nxt and h_vals.get("approval_decision") == decision:
                            resume_snap = hist
                            invoke_input = None
                            break
                        if "approval_gate" in nxt:
                            resume_snap = hist
                            invoke_input = Command(resume={"decision": decision, "note": note})
                            break
                except Exception:
                    resume_snap = None
                if resume_snap is None:
                    msg = (
                        "Approval checkpoint is missing for this task; cannot resume without restarting. "
                        "Please submit a new task."
                    )
                    return {
                        **task_doc,
                        "status": "failed",
                        "error": msg,
                        "result": f"Task could not be completed: {msg}",
                        "updated_at": utc_now_iso(),
                    }
                config = resume_snap.config
                has_next = True
            elif snap_vals.get("approval_decision") == decision or snap_vals.get("final_response"):
                recovered = self._snapshot_to_task_doc(task_doc, snap_vals, interrupted=False)
                if decision == "rejected" and draft_before is None:
                    draft_before = self.recover_draft_from_checkpoint_history(task_doc["task_id"])
                draft_to_persist = self._build_resumed_draft_payload(draft_before, decision, note, recovered)
                if draft_to_persist is not None:
                    recovered["_draft_to_persist"] = draft_to_persist
                return recovered
            else:
                msg = (
                    "Approval checkpoint is missing for this task; cannot resume without restarting. "
                    "Please submit a new task."
                )
                return {
                    **task_doc,
                    "status": "failed",
                    "error": msg,
                    "result": f"Task could not be completed: {msg}",
                    "updated_at": utc_now_iso(),
                }

        if guard is not None:
            guard.check()

        try:
            output = active_graph.invoke(invoke_input, config=config)
            if guard is not None:
                guard.check()
            latest_config = {"configurable": {"thread_id": task_doc["task_id"]}}
            post_snap = active_graph.get_state(latest_config)
            updated = self._snapshot_to_task_doc(task_doc, output, interrupted=bool(post_snap.next))
            draft_to_persist = self._build_resumed_draft_payload(draft_before, decision, note, updated)
            if draft_to_persist is not None:
                updated["_draft_to_persist"] = draft_to_persist
            return updated
        except ExecutionAbortError:
            raise
        except Exception as exc:
            err = f"Failed to resume approval checkpoint ({type(exc).__name__})."
            return {
                **task_doc,
                "status": "failed",
                "error": err,
                "result": f"Task could not be completed: {err}",
                "updated_at": utc_now_iso(),
            }

    def recover_draft_from_checkpoint_history(self, task_id: str) -> dict[str, Any] | None:
        """Recover the original pending_draft dict from historical SQLite checkpoints.

        Used for rejected-draft audit durability: after approval_gate discards pending_draft
        from the latest state and tasks.pending_draft is cleared to NULL, the prior checkpoint
        still contains the original draft payload (draft_id, recipients, subject, body).
        """
        if self.graph is None:
            return None
        config = {"configurable": {"thread_id": task_id}}
        try:
            for snap in self.graph.get_state_history(config):
                vals = getattr(snap, "values", None) or {}
                draft = vals.get("pending_draft")
                if isinstance(draft, dict) and draft.get("draft_id"):
                    return dict(draft)
        except Exception as exc:
            logger.warning(
                "Could not read checkpoint history for task %s (%s).",
                task_id,
                type(exc).__name__,
            )
        return None

    def execute_claimed_task(
        self,
        task_doc: dict[str, Any],
        guard: ExecutionGuard | None = None,
    ) -> dict[str, Any]:
        """Execute a task already claimed by the worker using thread_id = task_id.

        Key guarantees:
        - Reuses the existing LangGraph graph, nodes, tools, and session memory.
        - Wraps the checkpointer with FencedCheckpointer(guard) so lease loss, cancellation,
          timeout, or shutdown block further SQLite checkpoint writes immediately.
        - Pre-inspects the existing checkpoint for thread_id = task_id BEFORE invoking so a
          crash after checkpoint write (e.g. awaiting approval or final response) recovers
          without restarting the workflow or re-calling Ollama.
        - Returns the proposed task doc WITHOUT mutating Supabase directly; the worker applies
          fenced DB updates using (worker_id, lease_token).
        """
        if self.checkpointer is None:
            raise RuntimeError("TaskRunner checkpointer is disabled; only the worker executes tasks.")

        if guard is not None:
            guard.check()
            active_graph = build_agent_graph(
                checkpointer=FencedCheckpointer(self.checkpointer, guard),
                llm_factory=self._llm_factory,
            )
        else:
            active_graph = self.graph

        task_id = task_doc["task_id"]
        sess_id = task_doc["session_id"]
        user_id = task_doc.get("user_id")
        prompt = task_doc["prompt"]
        config = {"configurable": {"thread_id": task_id}}

        # Phase 3: If a human approval/rejection decision is persisted, resume the exact checkpoint.
        if task_doc.get("pending_decision") in ("approved", "rejected"):
            return self._execute_approval_resume(
                task_doc=task_doc,
                active_graph=active_graph,
                config=config,
                guard=guard,
            )

        # 1. Crash-recovery pre-check: inspect existing checkpoint for thread_id = task_id.
        existing_snap = active_graph.get_state(config)
        if existing_snap and getattr(existing_snap, "values", None):
            snap_vals = dict(existing_snap.values)
            if existing_snap.next and snap_vals.get("pending_draft"):
                return self._snapshot_to_task_doc(task_doc, snap_vals, interrupted=True)
            if not existing_snap.next and (snap_vals.get("final_response") or snap_vals.get("error")):
                snap_err = snap_vals.get("error")
                # Only recover terminal checkpoints; allow retrying transient/timeout errors.
                if not (snap_err and classify_failure(error_text=str(snap_err)) in ("transient", "timeout")):
                    return self._snapshot_to_task_doc(task_doc, snap_vals, interrupted=False)

        if guard is not None:
            guard.check()

        # 2. No completed/paused checkpoint yet -> run existing workflow from start.
        memory_context = self._build_session_memory_context(sess_id, user_id=user_id)
        system_content = AGENT_SYSTEM_PROMPT
        if memory_context:
            system_content = f"{AGENT_SYSTEM_PROMPT}\n\n{memory_context}"

        initial_state = {
            "task_id": task_id,
            "session_id": sess_id,
            "user_prompt": prompt,
            "intent": "general",
            "required_tools": [],
            "inline_emails": [],
            "router_retries": 0,
            "empty_result_retries": 0,
            "plan": [],
            "messages": [
                SystemMessage(content=system_content),
                HumanMessage(content=prompt),
            ],
            "step_count": 0,
            "max_steps": int(task_doc.get("max_steps") or settings.agent_max_steps),
            "steps": [],
            "tool_calls": [],
            "pending_draft": None,
            "approval_decision": None,
            "approval_note": None,
            "final_response": None,
            "error": None,
            "status": "running",
        }

        try:
            output = active_graph.invoke(initial_state, config=config)
            if guard is not None:
                guard.check()
            snapshot = active_graph.get_state(config)
            interrupted = bool(snapshot.next)
            return self._snapshot_to_task_doc(task_doc, output, interrupted=interrupted)
        except ExecutionAbortError:
            raise
        except Exception as exc:
            return {
                **task_doc,
                "status": "failed",
                "error": f"Workflow execution failed ({type(exc).__name__}).",
                "result": f"Task could not be completed: Workflow execution failed ({type(exc).__name__}).",
                "updated_at": utc_now_iso(),
            }

    def start_task(
        self,
        prompt: str,
        session_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        sess_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()

        base = {
            "task_id": task_id,
            "session_id": sess_id,
            "user_id": user_id,
            "prompt": prompt,
            "status": "running",
            "plan": [],
            "steps": [],
            "tool_calls": [],
            "pending_draft": None,
            "result": None,
            "error": None,
            "step_count": 0,
            "max_steps": settings.agent_max_steps,
            "created_at": now,
            "updated_at": now,
        }
        self._persist_task(base)

        memory_context = self._build_session_memory_context(sess_id, user_id=user_id)
        system_content = AGENT_SYSTEM_PROMPT
        if memory_context:
            system_content = f"{AGENT_SYSTEM_PROMPT}\n\n{memory_context}"

        initial_state = {
            "task_id": task_id,
            "session_id": sess_id,
            "user_prompt": prompt,
            "intent": "general",
            "required_tools": [],
            "inline_emails": [],
            "router_retries": 0,
            "empty_result_retries": 0,
            "plan": [],
            "messages": [
                SystemMessage(content=system_content),
                HumanMessage(content=prompt),
            ],
            "step_count": 0,
            "max_steps": settings.agent_max_steps,
            "steps": [],
            "tool_calls": [],
            "pending_draft": None,
            "approval_decision": None,
            "approval_note": None,
            "final_response": None,
            "error": None,
            "status": "running",
        }

        config = {"configurable": {"thread_id": task_id}}
        try:
            output = self.graph.invoke(initial_state, config=config)
            snapshot = self.graph.get_state(config)
            interrupted = bool(snapshot.next)
            doc = self._snapshot_to_task_doc(base, output, interrupted=interrupted)
            if doc.get("pending_draft"):
                self._persist_draft(doc["pending_draft"])
            self._persist_task(doc)
            return doc
        except Exception as exc:
            base["status"] = "failed"
            base["error"] = f"Workflow execution failed ({type(exc).__name__})."
            base["result"] = f"Task could not be completed: {base['error']}"
            base["updated_at"] = utc_now_iso()
            self._persist_task(base)
            return base

    def get_task(self, task_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        return self._repo.get(task_id=task_id, user_id=user_id)

    def list_tasks(
        self,
        limit: int = 30,
        user_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._repo.list(limit=limit, user_id=user_id, status=status)

    def resolve_approval(
        self,
        task_id: str,
        decision: str,
        note: str | None = None,
        user_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resume a persisted interrupted task with 'approved' or 'rejected'."""
        if self.graph is None:
            raise RuntimeError(
                "Checkpoint access is disabled in the API process so only the worker writes checkpoints.sqlite."
            )
        existing = self.get_task(task_id, user_id=user_id)
        if not existing:
            return "not_found", None
        if existing.get("status") != "awaiting_approval" or not existing.get("pending_draft"):
            return "invalid_state", existing

        draft_before = dict(existing["pending_draft"])
        config = {"configurable": {"thread_id": task_id}}
        snapshot = self.graph.get_state(config)
        if not snapshot or not snapshot.next:
            return "checkpoint_missing", existing

        try:
            output = self.graph.invoke(
                Command(resume={"decision": decision, "note": note}),
                config=config,
            )
            post_snap = self.graph.get_state(config)
            interrupted = bool(post_snap.next)
            updated = self._snapshot_to_task_doc(existing, output, interrupted=interrupted)

            if decision == "approved" and updated.get("pending_draft"):
                self._persist_draft(updated["pending_draft"])
            elif decision == "rejected":
                draft_before["status"] = "rejected"
                draft_before["note"] = note
                draft_before["updated_at"] = utc_now_iso()
                self._persist_draft(draft_before)

            self._persist_task(updated)
            return "ok", updated
        except Exception as exc:
            existing["status"] = "failed"
            existing["error"] = f"Failed to resume task ({type(exc).__name__})."
            existing["updated_at"] = utc_now_iso()
            self._persist_task(existing)
            return "ok", existing
