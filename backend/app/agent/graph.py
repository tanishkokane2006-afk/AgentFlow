from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Callable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from app.agent.llm import create_chat_model, format_llm_error
from app.agent.router import classify_intent
from app.agent.state import AgentState
from app.config import settings
from app.db import utc_now_iso
from app.tools.db_query import db_query_tool, get_schema_feedback
from app.tools.document_search import document_search_tool
from app.tools.email_draft import email_draft_tool
from app.tools.rest_api import rest_api_call_tool

ALL_TOOLS = [db_query_tool, document_search_tool, email_draft_tool, rest_api_call_tool]
TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}

MAX_ROUTER_RETRIES = 2
MAX_EMPTY_RESULT_RETRIES = 1
_EMAIL_IN_TEXT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

PLAN_SYSTEM_PROMPT = """You are a concise business workflow planner.
Given a user request, write 2 to 4 short numbered steps to accomplish it.
Return plain numbered text lines only (1. ... 2. ...). Do not return JSON."""

AGENT_SYSTEM_PROMPT = """You are AgentFlow, a read-only business workflow assistant with four tools:
1. db_query: read-only query on Supabase Postgres tables 'candidates' or 'job_postings'.
   - candidates fields: name, email, skills (list -> use $in), cgpa (number), branch (CSE, IT, AI&DS, ECE, ME), year (int), experience_months (int).
   - job_postings fields: code, title, department, location, employment_type ('Full-time' or 'Internship'), status ('open' or 'closed'), skills_required (list -> use $in), min_cgpa (number).
   - Allowed operators: $gt, $gte, $lt, $lte, $eq, $ne, $in, $nin, $regex, $options. Put multiple conditions as separate keys in filters (do NOT use top-level $and).
2. document_search: semantic search over hiring policies, interview rounds/guidelines, outreach policy, remote/internship/PPO FAQ, and privacy FAQ.
3. email_draft: create an email DRAFT only (never sends emails). Human approval happens automatically after you call email_draft.
4. rest_api_call: read-only HTTP GET to explicitly allowlisted REST URLs (REST_API_ALLOWLIST) with timeout and size limits.

Tool-use rules:
- If the user asks to write, draft, compose, send, reach out by email, or email someone, call email_draft. Use db_query only to look up data.
- If the user already gives an email address and asks to write/draft/send them an email, call email_draft directly (do NOT query db_query first).
- If the user gives only a person's name or search criteria and asks to email them, first call db_query to get their email address(es), then call email_draft with those exact emails.
- For policy, interview guideline, remote work, PPO, or privacy questions, always call document_search.
- If a request is impossible or unsafe (such as deleting/modifying records or fetching live weather/web data), politely explain you cannot do it. Never invent records or claim an email was sent.

Response formatting (ChatGPT-style, clean and scannable):
- Start with a concise 1-sentence intro answering directly (e.g., "Here are the 6 currently open roles:").
- When listing 2 or more job postings or candidates, ALWAYS present them as a clean Markdown table instead of comma-separated bold walls:
  - For job postings: `| Code | Title | Department | Location | Type | Min CGPA | Skills |`
  - For candidates: `| Name | Branch | CGPA | Experience | Skills | Email |`
- For policy or FAQ answers, write a crisp 1-2 sentence direct answer followed by short bullet points with bold lead-ins.
- Keep it tight, friendly, and readable. End with one short, helpful follow-up suggestion when appropriate.

Short examples:
Example 1 (candidate lookup):
User: "Find Python candidates with CGPA above 8.0"
-> Call db_query(collection="candidates", filters={"skills": {"$in": ["Python"]}, "cgpa": {"$gt": 8.0}})

Example 2 (open job postings):
User: "List open full-time jobs"
-> Call db_query(collection="job_postings", filters={"status": "open", "employment_type": "Full-time"})

Example 3 (policy / FAQ question):
User: "How many interview rounds do we have?"
-> Call document_search(query="interview rounds process", top_k=3)

Example 4 (email task with address given):
User: "Write a message to aarav.demo@example.com about the backend role"
-> Call email_draft(recipients=["aarav.demo@example.com"], subject="Backend Role Next Steps", body="Hi Aarav, we reviewed your profile for the backend role and will share next steps soon. Reply to opt out.")

Example 5 (email task by name only):
User: "Draft an email to Aarav Demo about the interview"
-> First call db_query(collection="candidates", filters={"name": {"$regex": "Aarav", "$options": "i"}})
-> Copy the exact email address returned by db_query (never write placeholders) into email_draft(recipients=[...], subject="...", body="...")"""


def _append_step(state: AgentState, node: str, message: str) -> list[dict[str, Any]]:
    steps = list(state.get("steps") or [])
    steps.append(
        {
            "step": len(steps) + 1,
            "node": node,
            "message": message,
            "timestamp": utc_now_iso(),
        }
    )
    return steps


def _parse_plan(raw_text: str) -> list[str]:
    if not raw_text:
        return ["Analyze the request and gather relevant data with tools.", "Summarize the result."]
    lines: list[str] = []
    for line in raw_text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        cleaned = re.sub(r"^(?:\d+[\.\)]\s*|[-*]\s*)", "", cleaned).strip()
        if cleaned:
            lines.append(cleaned)
    if not lines:
        return ["Analyze the request and gather relevant data with tools.", "Summarize the result."]
    return lines[:5]


def _preview_json(raw: str, max_len: int = 240) -> str:
    text = (raw or "").replace("\n", " ").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _normalize_tool_args(args: Any) -> dict[str, Any]:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        parsed = json.loads(args)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Tool arguments must be a JSON object.")


def _format_tool_error(tool_name: str, exc: Exception) -> str:
    """Return short, actionable feedback for invalid tool arguments (no Pydantic URLs)."""
    if isinstance(exc, ValidationError):
        issues = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(p) for p in err.get("loc", [])) or "arguments"
            msg = str(err.get("msg") or "invalid value")
            issues.append(f"{loc}: {msg}")
        summary = "; ".join(issues)
        if tool_name == "db_query":
            return f"Invalid arguments for db_query ({summary}). {get_schema_feedback()}"
        if tool_name == "email_draft":
            return (
                f"Invalid arguments for email_draft ({summary}). "
                "Required: recipients (non-empty list of valid emails), subject (3-150 chars), body (10-4000 chars)."
            )
        if tool_name == "document_search":
            return (
                f"Invalid arguments for document_search ({summary}). "
                "Required: query (string, min 2 chars); optional: top_k (integer 1-5)."
            )
        if tool_name == "rest_api_call":
            return (
                f"Invalid arguments for rest_api_call ({summary}). "
                "Required: url (allowlisted http/https URL); method must be 'GET'."
            )
        return f"Invalid arguments for {tool_name} ({summary})."
    if isinstance(exc, ValueError):
        return f"Tool '{tool_name}' argument error: {exc}"
    return f"Tool '{tool_name}' failed ({type(exc).__name__})."


def _succeeded_tool_names(state: AgentState) -> set[str]:
    done: set[str] = set()
    for tc in state.get("tool_calls") or []:
        if tc.get("status") in ("ok", "pending_approval", "approved"):
            name = str(tc.get("tool_name") or "")
            if name:
                done.add(name)
    return done


def _collect_known_emails(state: AgentState) -> list[str]:
    emails: list[str] = list(state.get("inline_emails") or [])
    for msg in state.get("messages") or []:
        if isinstance(msg, ToolMessage) and getattr(msg, "name", "") == "db_query":
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            for match in _EMAIL_IN_TEXT_RE.findall(content):
                low = match.lower()
                if low not in emails:
                    emails.append(low)
    return emails


def _last_db_query_payload(state: AgentState) -> dict[str, Any] | None:
    """Return the parsed JSON payload of the latest db_query ToolMessage, if any."""
    for msg in reversed(state.get("messages") or []):
        if isinstance(msg, ToolMessage) and getattr(msg, "name", "") == "db_query":
            try:
                data = json.loads(msg.content if isinstance(msg.content, str) else "{}")
                return data if isinstance(data, dict) else None
            except Exception:
                return None
    return None


def _last_db_query_was_empty(state: AgentState) -> bool:
    data = _last_db_query_payload(state)
    return bool(data and data.get("ok") is True and data.get("count") == 0)


def _format_cell(val: Any) -> str:
    if val is None:
        return "—"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val) if val else "—"
    return str(val).replace("|", "/").replace("\n", " ").strip() or "—"


def _build_db_table_response(payload: dict[str, Any]) -> str:
    """Build a truthful Markdown table directly from actual db_query rows."""
    collection = str(payload.get("collection") or "records")
    rows = payload.get("results") or []
    if not rows:
        return f"No matching records were found in `{collection}`."

    if collection == "job_postings":
        cols = [
            ("code", "Code"),
            ("title", "Title"),
            ("department", "Department"),
            ("location", "Location"),
            ("employment_type", "Type"),
            ("status", "Status"),
            ("min_cgpa", "Min CGPA"),
            ("skills_required", "Skills"),
        ]
        noun = "job posting" if len(rows) == 1 else "job postings"
    else:
        cols = [
            ("name", "Name"),
            ("branch", "Branch"),
            ("cgpa", "CGPA"),
            ("experience_months", "Exp (mo)"),
            ("skills", "Skills"),
            ("email", "Email"),
        ]
        noun = "candidate" if len(rows) == 1 else "candidates"

    header = "| " + " | ".join(label for _, label in cols) + " |"
    sep = "| " + " | ".join("---" for _ in cols) + " |"
    body_lines = [
        "| " + " | ".join(_format_cell(row.get(key)) for key, _ in cols) + " |"
        for row in rows
        if isinstance(row, dict)
    ]
    return "\n".join(
        [
            f"Found {len(rows)} matching {noun}:",
            "",
            header,
            sep,
            *body_lines,
        ]
    )


def _invalid_email_draft_count(state: AgentState) -> int:
    count = 0
    for tc in state.get("tool_calls") or []:
        if tc.get("tool_name") == "email_draft" and tc.get("status") == "error":
            preview = str(tc.get("result_preview") or "").lower()
            if "invalid email" in preview or "placeholder" in preview:
                count += 1
    return count


def build_agent_graph(
    checkpointer: BaseCheckpointSaver | None = None,
    llm_factory: Callable[[list | None], Any] | None = None,
):
    """Build and compile the stateful LangGraph workflow.

    Nodes:
      route_intent -> plan -> agent -> tools -> (approval_gate | agent)
                                   \\-> router_nudge -> agent (bounded retry if required tool skipped or empty query)
                                   \\-> respond -> END
    """
    make_llm = llm_factory or create_chat_model

    def route_intent_node(state: AgentState) -> dict[str, Any]:
        """Deterministic intent router executed before planning/agent turns."""
        result = classify_intent(state.get("user_prompt") or "")
        req_str = ", ".join(result.required_tools) if result.required_tools else "none"
        step_msg = f"Intent router classified task as '{result.intent}' (required tools: {req_str})."

        extra_messages: list[SystemMessage] = []
        if result.intent == "refusal_write":
            extra_messages.append(
                SystemMessage(
                    content=(
                        "Router note: This request asks to delete or modify database records. "
                        "AgentFlow is strictly read-only and has NO write/delete tools. "
                        "Politely decline without pretending changes were made."
                    )
                )
            )
        elif result.intent == "email" and result.inline_emails:
            extra_messages.append(
                SystemMessage(
                    content=(
                        "Router note: This is an email drafting request with recipient email(s) already provided "
                        f"({', '.join(result.inline_emails)}). Call email_draft directly now—do NOT call db_query first."
                    )
                )
            )
        elif result.intent == "email":
            extra_messages.append(
                SystemMessage(
                    content=(
                        "Router note: This is an email drafting request. If you need the recipient's email address, "
                        "look them up in 'candidates' with db_query first, then MUST call email_draft."
                    )
                )
            )
        elif result.intent == "lookup_and_email":
            extra_messages.append(
                SystemMessage(
                    content=(
                        "Router note: First call db_query to find the matching candidates and their email addresses, "
                        "then call email_draft using every returned email address."
                    )
                )
            )
        elif result.intent == "document":
            extra_messages.append(
                SystemMessage(
                    content="Router note: This is a policy/guideline/FAQ question. Call document_search to ground your answer."
                )
            )

        out: dict[str, Any] = {
            "intent": result.intent,
            "required_tools": list(result.required_tools),
            "inline_emails": list(result.inline_emails),
            "router_retries": 0,
            "empty_result_retries": 0,
            "steps": _append_step(state, "route_intent", step_msg),
        }
        if extra_messages:
            out["messages"] = extra_messages
        return out

    def plan_node(state: AgentState) -> dict[str, Any]:
        prompt = state["user_prompt"]
        try:
            llm = make_llm(None)
            resp = llm.invoke(
                [
                    SystemMessage(content=PLAN_SYSTEM_PROMPT),
                    HumanMessage(content=prompt),
                ]
            )
            raw_content = resp.content if isinstance(resp.content, str) else str(resp.content)
            plan_steps = _parse_plan(raw_content)
            msg = f"Planned {len(plan_steps)} step(s)."
            return {
                "plan": plan_steps,
                "steps": _append_step(state, "plan", msg),
                "status": "running",
            }
        except Exception as exc:
            err_msg = format_llm_error(exc)
            return {
                "plan": [],
                "error": err_msg,
                "status": "failed",
                "steps": _append_step(state, "plan", f"Planning failed: {err_msg}"),
            }

    def agent_node(state: AgentState) -> dict[str, Any]:
        if state.get("error"):
            return {}

        step_count = int(state.get("step_count") or 0) + 1
        max_steps = int(state.get("max_steps") or settings.agent_max_steps)

        if step_count > max_steps:
            err = f"Stopped after reaching max steps limit ({max_steps}) to prevent an infinite loop."
            return {
                "step_count": step_count - 1,
                "error": err,
                "status": "failed",
                "steps": _append_step(state, "agent", err),
            }

        try:
            llm_with_tools = make_llm(ALL_TOOLS)
            messages = list(state.get("messages") or [])
            resp = llm_with_tools.invoke(messages)

            if not isinstance(resp, AIMessage):
                raise ValueError("Model returned an unexpected message format.")

            tool_calls = list(getattr(resp, "tool_calls", None) or [])
            # Small local models occasionally return an empty stop turn after tool output.
            if not tool_calls and not (isinstance(resp.content, str) and resp.content.strip()):
                retry_resp = llm_with_tools.invoke(
                    messages
                    + [
                        HumanMessage(
                            content="Continue from the tool results above: either call the next required tool (such as email_draft) or write a concise final response."
                        )
                    ]
                )
                if isinstance(retry_resp, AIMessage):
                    resp = retry_resp
                    tool_calls = list(getattr(resp, "tool_calls", None) or [])

            if tool_calls:
                names = ", ".join(tc.get("name", "unknown") for tc in tool_calls)
                step_msg = f"Selected tool(s): {names}."
            else:
                step_msg = "Generated response without additional tool calls."

            return {
                "messages": [resp],
                "step_count": step_count,
                "steps": _append_step(state, "agent", step_msg),
            }
        except Exception as exc:
            err_msg = format_llm_error(exc)
            return {
                "step_count": step_count,
                "error": err_msg,
                "status": "failed",
                "steps": _append_step(state, "agent", f"Agent call failed: {err_msg}"),
            }

    def tools_node(state: AgentState) -> dict[str, Any]:
        messages = state.get("messages") or []
        last_msg = messages[-1] if messages else None
        requested_calls = list(getattr(last_msg, "tool_calls", None) or [])

        tool_messages: list[ToolMessage] = []
        tool_call_logs = list(state.get("tool_calls") or [])
        steps = list(state.get("steps") or [])
        pending_draft = state.get("pending_draft")

        for tc in requested_calls:
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
            tool_name = str(tc.get("name") or "")
            raw_args = tc.get("args", {})
            t0 = time.perf_counter()

            if tool_name not in TOOLS_BY_NAME:
                err_payload = {"ok": False, "error": f"Unknown tool '{tool_name}'. Allowed: {', '.join(TOOLS_BY_NAME)}."}
                raw_out = json.dumps(err_payload)
                duration_ms = int((time.perf_counter() - t0) * 1000)
                tool_call_logs.append(
                    {
                        "call_id": call_id,
                        "tool_name": tool_name or "unknown",
                        "arguments": raw_args if isinstance(raw_args, dict) else {"raw": str(raw_args)},
                        "status": "error",
                        "result_preview": _preview_json(raw_out),
                        "duration_ms": duration_ms,
                        "timestamp": utc_now_iso(),
                    }
                )
                steps.append(
                    {
                        "step": len(steps) + 1,
                        "node": "tools",
                        "message": f"Rejected unknown tool '{tool_name}'.",
                        "timestamp": utc_now_iso(),
                    }
                )
                tool_messages.append(ToolMessage(content=raw_out, tool_call_id=call_id, name=tool_name or "unknown"))
                continue

            try:
                args = _normalize_tool_args(raw_args)
                raw_out = TOOLS_BY_NAME[tool_name].invoke(args)
                if not isinstance(raw_out, str):
                    raw_out = json.dumps(raw_out, default=str)
                parsed_out = json.loads(raw_out) if raw_out.strip().startswith("{") else {"ok": True}
                ok = bool(parsed_out.get("ok", True))
                duration_ms = int((time.perf_counter() - t0) * 1000)

                log_status = "ok" if ok else "error"
                if tool_name == "email_draft" and ok and isinstance(parsed_out.get("draft"), dict):
                    draft_obj = parsed_out["draft"]
                    draft_obj["task_id"] = state.get("task_id", "")
                    pending_draft = draft_obj
                    log_status = "pending_approval"
                elif tool_name == "email_draft" and not ok:
                    # Help the model copy a real address instead of repeating a placeholder.
                    known = _collect_known_emails(state)
                    if known and "error" in parsed_out:
                        parsed_out["error"] = (
                            f"{parsed_out['error']} Real email address(es) from this task: {', '.join(known)}."
                        )
                        raw_out = json.dumps(parsed_out)

                tool_call_logs.append(
                    {
                        "call_id": call_id,
                        "tool_name": tool_name,
                        "arguments": args,
                        "status": log_status,
                        "result_preview": _preview_json(raw_out),
                        "duration_ms": duration_ms,
                        "timestamp": utc_now_iso(),
                    }
                )
                steps.append(
                    {
                        "step": len(steps) + 1,
                        "node": "tools",
                        "message": f"Executed '{tool_name}' ({log_status}, {duration_ms}ms).",
                        "timestamp": utc_now_iso(),
                    }
                )
                tool_messages.append(ToolMessage(content=raw_out, tool_call_id=call_id, name=tool_name))
            except Exception as exc:
                duration_ms = int((time.perf_counter() - t0) * 1000)
                err_msg = _format_tool_error(tool_name, exc)
                raw_out = json.dumps({"ok": False, "error": err_msg})
                tool_call_logs.append(
                    {
                        "call_id": call_id,
                        "tool_name": tool_name,
                        "arguments": raw_args if isinstance(raw_args, dict) else {"raw": str(raw_args)},
                        "status": "error",
                        "result_preview": _preview_json(raw_out),
                        "duration_ms": duration_ms,
                        "timestamp": utc_now_iso(),
                    }
                )
                steps.append(
                    {
                        "step": len(steps) + 1,
                        "node": "tools",
                        "message": f"Returned validation feedback for '{tool_name}'.",
                        "timestamp": utc_now_iso(),
                    }
                )
                tool_messages.append(ToolMessage(content=raw_out, tool_call_id=call_id, name=tool_name))

        return {
            "messages": tool_messages,
            "tool_calls": tool_call_logs,
            "steps": steps,
            "pending_draft": pending_draft,
        }

    def router_nudge_node(state: AgentState) -> dict[str, Any]:
        """Bounded corrective turn when a required tool was skipped or db_query returned 0 rows."""
        required = list(state.get("required_tools") or [])
        done = _succeeded_tool_names(state)
        missing = [t for t in required if t not in done]
        router_retries = int(state.get("router_retries") or 0)
        empty_retries = int(state.get("empty_result_retries") or 0)

        # Case 1: Empty db_query result -> allow one retry with schema/enum guidance.
        if _last_db_query_was_empty(state) and empty_retries < MAX_EMPTY_RESULT_RETRIES:
            known_emails = _collect_known_emails(state)
            if "email_draft" in missing and known_emails:
                msg = (
                    f"The database query returned 0 results, but recipient email(s) are already available: "
                    f"{', '.join(known_emails)}. Call email_draft now with those email(s), a clear subject, and body."
                )
                step_note = "Router nudged agent to call email_draft using inline recipient email(s)."
                return {
                    "router_retries": router_retries + 1,
                    "empty_result_retries": empty_retries + 1,
                    "messages": [HumanMessage(content=msg)],
                    "steps": _append_step(state, "router_nudge", step_note),
                }
            msg = (
                "The previous db_query returned 0 results. Retry ONCE with corrected/broader filters. "
                f"{get_schema_feedback()} "
                "Tips: use 'email' for email addresses, '$regex' with '$options': 'i' for partial names/titles, "
                "'$in' for skills lists, status 'open'/'closed', employment_type 'Full-time'/'Internship'."
            )
            return {
                "empty_result_retries": empty_retries + 1,
                "messages": [HumanMessage(content=msg)],
                "steps": _append_step(state, "router_nudge", "Nudged agent to retry empty db_query once with schema hints."),
            }

        # Case 2: Required tool was not called yet.
        known_emails = _collect_known_emails(state)
        if "email_draft" in missing:
            if known_emails:
                msg = (
                    f"You have not called email_draft yet. Call email_draft NOW using recipients={known_emails}, "
                    "a concise subject, and a polite plain-text body (including next steps and an opt-out line). "
                    "Remember: email_draft only creates a draft for human approval; it never sends emails."
                )
            else:
                msg = (
                    "You have not called email_draft yet. First call db_query on 'candidates' "
                    "with a case-insensitive $regex on 'name' (or skills/cgpa filter) to get the real email address(es), "
                    "then call email_draft."
                )
            target = "email_draft"
        elif "document_search" in missing:
            msg = (
                "You have not called document_search yet. Call document_search with a short query "
                "for the relevant policy or FAQ before answering."
            )
            target = "document_search"
        else:
            msg = (
                f"You have not called db_query yet. Call db_query using the valid schema: "
                f"{get_schema_feedback()}"
            )
            target = "db_query"

        return {
            "router_retries": router_retries + 1,
            "messages": [HumanMessage(content=msg)],
            "steps": _append_step(state, "router_nudge", f"Router nudged agent to call missing tool '{target}'."),
        }

    def approval_gate_node(state: AgentState) -> dict[str, Any]:
        draft = state.get("pending_draft")
        if not draft or draft.get("status") != "pending_approval":
            return {}

        decision_payload = interrupt(
            {
                "type": "email_draft_approval",
                "task_id": state.get("task_id"),
                "draft": draft,
                "message": "Approve or reject this email draft before finalizing. No email will be sent.",
            }
        )

        decision = "rejected"
        note: str | None = None
        if isinstance(decision_payload, dict):
            raw_dec = str(decision_payload.get("decision", "")).lower().strip()
            if raw_dec in ("approved", "approve"):
                decision = "approved"
            note = decision_payload.get("note")
        elif isinstance(decision_payload, str) and decision_payload.lower().strip() in ("approved", "approve"):
            decision = "approved"

        updated_draft = dict(draft)
        updated_draft["status"] = decision
        updated_draft["note"] = note
        updated_draft["updated_at"] = utc_now_iso()

        tool_logs = []
        for item in state.get("tool_calls") or []:
            copy_item = dict(item)
            if copy_item.get("tool_name") == "email_draft" and copy_item.get("status") == "pending_approval":
                copy_item["status"] = decision
            tool_logs.append(copy_item)

        if decision == "approved":
            step_msg = f"Email draft '{updated_draft['draft_id']}' approved by human reviewer (draft finalized, not sent)."
            human_msg = (
                f"Human reviewer APPROVED email draft '{updated_draft['draft_id']}' "
                f"for {', '.join(updated_draft['recipients'])}. Provide a brief final summary confirming the draft is finalized and NOT sent."
            )
            next_status = "running"
        else:
            step_msg = f"Email draft '{updated_draft['draft_id']}' rejected by human reviewer and discarded."
            human_msg = (
                f"Human reviewer REJECTED email draft '{updated_draft['draft_id']}'. "
                "The draft has been discarded."
            )
            next_status = "rejected"

        return {
            "pending_draft": updated_draft if decision == "approved" else None,
            "approval_decision": decision,
            "approval_note": note,
            "tool_calls": tool_logs,
            "status": next_status,
            "steps": _append_step(state, "approval_gate", step_msg),
            "messages": [HumanMessage(content=human_msg)],
        }

    def respond_node(state: AgentState) -> dict[str, Any]:
        if state.get("error"):
            err_msg = state["error"]
            return {
                "final_response": f"Task could not be completed: {err_msg}",
                "status": "failed",
                "steps": _append_step(state, "respond", "Returned safe error message."),
            }

        if state.get("approval_decision") == "approved":
            draft = state.get("pending_draft") or {}
            draft_id = draft.get("draft_id") or "unknown"
            recipients = ", ".join(draft.get("recipients") or []) or "none"
            subject = draft.get("subject") or "(no subject)"
            note_part = f"\n- **Reviewer note:** {state['approval_note']}" if state.get("approval_note") else ""
            body_text = str(draft.get("body") or "").strip()
            body_part = f"\n\n{body_text}" if body_text else ""
            return {
                "final_response": (
                    "The email draft has been **approved** and **finalized** (**not sent**).\n\n"
                    "- **Status:** approved (finalized, not sent)\n"
                    f"- **Draft ID:** `{draft_id}`\n"
                    f"- **To:** {recipients}\n"
                    f"- **Subject:** {subject}{note_part}{body_part}"
                ),
                "status": "completed",
                "steps": _append_step(
                    state,
                    "respond",
                    "Finalized approved email draft from authoritative checkpoint state (not sent).",
                ),
            }

        if state.get("approval_decision") == "rejected":
            note_part = f" Reviewer note: {state['approval_note']}" if state.get("approval_note") else ""
            return {
                "final_response": (
                    "The email draft was rejected by the reviewer and discarded. "
                    f"No email was finalized or sent.{note_part}"
                ),
                "status": "rejected",
                "steps": _append_step(state, "respond", "Finalized rejected task (draft discarded)."),
            }

        # Never fabricate rows or report success when a db_query was the main action.
        last_db = _last_db_query_payload(state)
        intent = state.get("intent") or "general"
        if not state.get("pending_draft") and not state.get("approval_decision"):
            if _invalid_email_draft_count(state) >= 2:
                return {
                    "final_response": (
                        "Could not create the email draft because no valid recipient email address was provided. "
                        "Please supply a valid email address and try again."
                    ),
                    "error": "No valid recipient email address available for email_draft.",
                    "status": "failed",
                    "steps": _append_step(state, "respond", "Stopped after repeated invalid/placeholder email recipients."),
                }
            if last_db is not None and intent in ("lookup", "general"):
                if last_db.get("ok") is False:
                    err_text = str(last_db.get("error") or "database query failed")
                    return {
                        "final_response": f"I couldn't retrieve records from the database: {err_text}",
                        "status": "completed",
                        "steps": _append_step(state, "respond", "Reported actual db_query failure instead of model text."),
                    }
                if last_db.get("ok") is True:
                    return {
                        "final_response": _build_db_table_response(last_db),
                        "status": "completed",
                        "steps": _append_step(state, "respond", "Built response table directly from database rows."),
                    }

        final_text = ""
        for msg in reversed(state.get("messages") or []):
            if isinstance(msg, AIMessage) and msg.content:
                final_text = msg.content if isinstance(msg.content, str) else str(msg.content)
                if final_text.strip():
                    break

        if not final_text.strip():
            final_text = "Task completed. Review the steps and tool call logs for details."

        return {
            "final_response": final_text.strip(),
            "status": "completed",
            "steps": _append_step(state, "respond", "Completed task and prepared final response."),
        }

    def route_after_plan(state: AgentState) -> str:
        if state.get("error"):
            return "respond"
        return "agent"

    def route_after_agent(state: AgentState) -> str:
        if state.get("error"):
            return "respond"
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
            return "tools"

        # If we already handled an approval decision, finish cleanly.
        if state.get("approval_decision"):
            return "respond"

        step_count = int(state.get("step_count") or 0)
        max_steps = int(state.get("max_steps") or settings.agent_max_steps)
        if step_count >= max_steps:
            return "respond"

        # Empty-result retry (once) before giving up.
        empty_retries = int(state.get("empty_result_retries") or 0)
        if _last_db_query_was_empty(state) and empty_retries < MAX_EMPTY_RESULT_RETRIES:
            return "router_nudge"

        # Enforce required tools from the deterministic intent router (bounded retries).
        required = list(state.get("required_tools") or [])
        done = _succeeded_tool_names(state)
        missing = [t for t in required if t not in done]
        router_retries = int(state.get("router_retries") or 0)
        if missing and router_retries < MAX_ROUTER_RETRIES:
            return "router_nudge"

        return "respond"

    def route_after_tools(state: AgentState) -> str:
        draft = state.get("pending_draft")
        if draft and draft.get("status") == "pending_approval":
            return "approval_gate"
        if _invalid_email_draft_count(state) >= 2:
            return "respond"
        return "agent"

    def route_after_approval(_state: AgentState) -> str:
        # Both approved and rejected decisions finalize deterministically from authoritative
        # checkpoint state so an extra LLM call cannot contradict DB/draft status.
        return "respond"

    graph = StateGraph(AgentState)
    graph.add_node("route_intent", route_intent_node)
    graph.add_node("plan", plan_node)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("router_nudge", router_nudge_node)
    graph.add_node("approval_gate", approval_gate_node)
    graph.add_node("respond", respond_node)

    graph.add_edge(START, "route_intent")
    graph.add_edge("route_intent", "plan")
    graph.add_conditional_edges("plan", route_after_plan, {"agent": "agent", "respond": "respond"})
    graph.add_conditional_edges(
        "agent",
        route_after_agent,
        {"tools": "tools", "router_nudge": "router_nudge", "respond": "respond"},
    )
    graph.add_edge("router_nudge", "agent")
    graph.add_conditional_edges(
        "tools",
        route_after_tools,
        {"approval_gate": "approval_gate", "agent": "agent", "respond": "respond"},
    )
    graph.add_conditional_edges("approval_gate", route_after_approval, {"agent": "agent", "respond": "respond"})
    graph.add_edge("respond", END)

    saver = checkpointer if checkpointer is not None else InMemorySaver()
    return graph.compile(checkpointer=saver)
