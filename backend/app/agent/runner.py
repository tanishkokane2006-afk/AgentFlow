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

logger = logging.getLogger(__name__)


class TaskRunner:
    """Orchestrates task lifecycle, session memory, saved LangGraph checkpoints, and Supabase persistence."""

    def __init__(
        self,
        llm_factory: Callable[[list | None], Any] | None = None,
        checkpoint_db_path: Path | str | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
    ) -> None:
        self._sqlite_conn: sqlite3.Connection | None = None
        if checkpointer is not None:
            self.checkpointer = checkpointer
        else:
            db_path = Path(checkpoint_db_path) if checkpoint_db_path is not None else settings.checkpoint_db_path
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._sqlite_conn = sqlite3.connect(str(db_path), check_same_thread=False)
            saver = SqliteSaver(self._sqlite_conn)
            saver.setup()
            self.checkpointer = saver
        self.graph = build_agent_graph(checkpointer=self.checkpointer, llm_factory=llm_factory)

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
        db = get_db()
        q = db.table("tasks").select("*").eq("task_id", task_id)
        if user_id:
            q = q.eq("user_id", user_id)
        resp = q.limit(1).execute()
        rows = resp.data or []
        return serialize_doc(rows[0]) if rows else None

    def list_tasks(self, limit: int = 30, user_id: str | None = None) -> list[dict[str, Any]]:
        db = get_db()
        capped = max(1, min(limit, 100))
        q = db.table("tasks").select("*")
        if user_id:
            q = q.eq("user_id", user_id)
        resp = q.order("created_at", desc=True).limit(capped).execute()
        return [serialize_doc(d) for d in (resp.data or [])]

    def resolve_approval(
        self,
        task_id: str,
        decision: str,
        note: str | None = None,
        user_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resume a persisted interrupted task with 'approved' or 'rejected'."""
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
