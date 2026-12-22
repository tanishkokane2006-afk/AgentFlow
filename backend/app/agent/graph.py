from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Callable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.agent.llm import create_chat_model, format_llm_error
from app.agent.state import AgentState
from app.config import settings
from app.db import utc_now_iso
from app.tools.document_search import document_search_tool
from app.tools.email_draft import email_draft_tool
from app.tools.mongo_query import mongo_query_tool

ALL_TOOLS = [mongo_query_tool, document_search_tool, email_draft_tool]
TOOLS_BY_NAME = {t.name: t for t in ALL_TOOLS}

PLAN_SYSTEM_PROMPT = """You are a concise business workflow planner.
Given a user request, write 2 to 4 short numbered steps to accomplish it.
Return plain numbered text lines only (1. ... 2. ...). Do not return JSON."""

AGENT_SYSTEM_PROMPT = """You are AgentFlow, a business workflow assistant with three tools:
- mongo_query: read-only find on 'candidates' (name, email, skills, cgpa, branch, year, experience_months) or 'job_postings' (code, title, department, location, employment_type, status, skills_required, min_cgpa). Operators: $gt, $gte, $lt, $lte, $eq, $ne, $in, $nin, $regex, $options.
- document_search: search company hiring policies, interview guidelines, and FAQs.
- email_draft: create an email DRAFT only (never sends emails). Human approval happens automatically after you call email_draft.

Rules:
- Use only facts and emails from tool outputs. Never invent records.
- If the user asks to shortlist candidates AND draft an email, first call mongo_query, then call email_draft using every email address from the returned results.
- Once all needed tools have run, write a concise plain-text or markdown summary. Never claim an email was sent."""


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


def build_agent_graph(
    checkpointer: InMemorySaver | None = None,
    llm_factory: Callable[[list | None], Any] | None = None,
):
    """Build and compile the stateful LangGraph workflow.

    Nodes: plan -> agent -> tools -> (approval_gate interrupt if email_draft created) -> agent/respond.
    """
    make_llm = llm_factory or create_chat_model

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
            # Perform one targeted nudge retry within the same node turn when safe.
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
                err_msg = f"Tool '{tool_name}' failed: {exc}" if isinstance(exc, ValueError) else f"Tool '{tool_name}' failed ({type(exc).__name__})."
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
                        "message": f"Tool '{tool_name}' errored safely.",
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

        # Find latest AI text response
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
        return "respond"

    def route_after_tools(state: AgentState) -> str:
        draft = state.get("pending_draft")
        if draft and draft.get("status") == "pending_approval":
            return "approval_gate"
        return "agent"

    def route_after_approval(state: AgentState) -> str:
        if state.get("approval_decision") == "rejected":
            return "respond"
        return "agent"

    graph = StateGraph(AgentState)
    graph.add_node("plan", plan_node)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("approval_gate", approval_gate_node)
    graph.add_node("respond", respond_node)

    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", route_after_plan, {"agent": "agent", "respond": "respond"})
    graph.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "respond": "respond"})
    graph.add_conditional_edges("tools", route_after_tools, {"approval_gate": "approval_gate", "agent": "agent"})
    graph.add_conditional_edges("approval_gate", route_after_approval, {"agent": "agent", "respond": "respond"})
    graph.add_edge("respond", END)

    saver = checkpointer if checkpointer is not None else InMemorySaver()
    return graph.compile(checkpointer=saver)
