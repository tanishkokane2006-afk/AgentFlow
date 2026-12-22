from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    task_id: str
    session_id: str
    user_prompt: str
    plan: list[str]
    messages: Annotated[list[BaseMessage], add_messages]
    step_count: int
    max_steps: int
    steps: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    pending_draft: dict[str, Any] | None
    approval_decision: str | None  # "approved" | "rejected" | None
    approval_note: str | None
    final_response: str | None
    error: str | None
    status: str
