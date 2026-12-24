from __future__ import annotations

import uuid
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.agent.graph import AGENT_SYSTEM_PROMPT, build_agent_graph
from app.config import settings
from app.db import get_db, serialize_doc, utc_now_iso


class TaskRunner:
    """Orchestrates task lifecycle, session memory, LangGraph interrupts, and Mongo persistence."""

    def __init__(self, llm_factory: Callable[[list | None], Any] | None = None) -> None:
        self.checkpointer = InMemorySaver()
        self.graph = build_agent_graph(checkpointer=self.checkpointer, llm_factory=llm_factory)

    def _build_session_memory_context(self, session_id: str) -> str:
        """Load recent tasks in the same session from MongoDB as lightweight conversation memory."""
        try:
            db = get_db()
            recent = list(
                db["tasks"]
                .find(
                    {"session_id": session_id, "status": {"$in": ["completed", "rejected"]}},
                    {"_id": 0, "prompt": 1, "status": 1, "result": 1},
                )
                .sort("created_at", DESCENDING)
                .limit(3)
            )
            if not recent:
                return ""
            recent.reverse()
            lines = ["Recent conversation memory for this session:"]
            for idx, item in enumerate(recent, start=1):
                res_snip = (item.get("result") or "").replace("\n", " ")[:220]
                lines.append(f"{idx}. User: {item.get('prompt', '')} -> [{item.get('status')}] {res_snip}")
            return "\n".join(lines)
        except PyMongoError:
            return ""

    def _persist_task(self, doc: dict[str, Any]) -> dict[str, Any]:
        db = get_db()
        db["tasks"].update_one({"task_id": doc["task_id"]}, {"$set": doc}, upsert=True)
        return doc

    def _persist_draft(self, draft: dict[str, Any] | None) -> None:
        if not draft:
            return
        try:
            db = get_db()
            db["email_drafts"].update_one({"draft_id": draft["draft_id"]}, {"$set": draft}, upsert=True)
        except PyMongoError:
            pass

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

    def start_task(self, prompt: str, session_id: str | None = None) -> dict[str, Any]:
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        sess_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()

        base = {
            "task_id": task_id,
            "session_id": sess_id,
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

        memory_context = self._build_session_memory_context(sess_id)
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

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        db = get_db()
        doc = db["tasks"].find_one({"task_id": task_id}, {"_id": 0})
        return serialize_doc(doc) if doc else None

    def list_tasks(self, limit: int = 30) -> list[dict[str, Any]]:
        db = get_db()
        capped = max(1, min(limit, 100))
        docs = list(
            db["tasks"]
            .find({}, {"_id": 0})
            .sort("created_at", DESCENDING)
            .limit(capped)
        )
        return [serialize_doc(d) for d in docs]

    def resolve_approval(
        self,
        task_id: str,
        decision: str,
        note: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resume an interrupted task with 'approved' or 'rejected'.

        Returns (status_code_key, task_doc):
          - ("not_found", None)
          - ("invalid_state", task_doc)
          - ("ok", updated_task_doc)
        """
        existing = self.get_task(task_id)
        if not existing:
            return "not_found", None
        if existing.get("status") != "awaiting_approval" or not existing.get("pending_draft"):
            return "invalid_state", existing

        draft_before = dict(existing["pending_draft"])
        config = {"configurable": {"thread_id": task_id}}
        snapshot = self.graph.get_state(config)
        if not snapshot or not snapshot.next:
            return "invalid_state", existing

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
