from __future__ import annotations

import json
import re
import uuid
from typing import Any

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.db import utc_now_iso

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MAX_RECIPIENTS = 25


def validate_email_draft(
    recipients: list[str],
    subject: str,
    body: str,
) -> tuple[list[str], str, str]:
    if not isinstance(recipients, list) or len(recipients) == 0:
        raise ValueError("recipients must be a non-empty list of email addresses.")
    if len(recipients) > MAX_RECIPIENTS:
        raise ValueError(f"Too many recipients (max {MAX_RECIPIENTS}).")

    cleaned_recipients: list[str] = []
    seen: set[str] = set()
    for addr in recipients:
        if not isinstance(addr, str):
            raise ValueError("Every recipient must be an email string.")
        norm = addr.strip().lower()
        if "<" in norm or ">" in norm or "email_from_" in norm:
            raise ValueError(
                f"Placeholder recipient '{addr}' is not allowed. "
                "Provide a real email address returned by db_query or the user."
            )
        if not _EMAIL_RE.match(norm):
            raise ValueError(f"Invalid email address: '{addr}'.")
        if norm not in seen:
            seen.add(norm)
            cleaned_recipients.append(norm)

    if not isinstance(subject, str) or len(subject.strip()) < 3:
        raise ValueError("subject must be at least 3 characters.")
    clean_subject = subject.strip()
    if len(clean_subject) > 150:
        raise ValueError("subject must be 150 characters or fewer.")

    if not isinstance(body, str) or len(body.strip()) < 10:
        raise ValueError("body must be at least 10 characters.")
    clean_body = body.strip()
    if len(clean_body) > 4000:
        raise ValueError("body must be 4000 characters or fewer.")

    return cleaned_recipients, clean_subject, clean_body


def build_email_draft(
    recipients: list[str],
    subject: str,
    body: str,
    task_id: str = "",
) -> dict[str, Any]:
    """Create an email draft object ONLY. Never sends email."""
    try:
        clean_recipients, clean_subject, clean_body = validate_email_draft(
            recipients=recipients,
            subject=subject,
            body=body,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "draft": None}

    now = utc_now_iso()
    draft = {
        "draft_id": f"draft_{uuid.uuid4().hex[:10]}",
        "task_id": task_id,
        "recipients": clean_recipients,
        "subject": clean_subject,
        "body": clean_body,
        "status": "pending_approval",
        "note": None,
        "created_at": now,
        "updated_at": now,
    }
    return {
        "ok": True,
        "message": "Email draft created and awaiting human approval. No email was sent.",
        "draft": draft,
    }


class EmailDraftInput(BaseModel):
    recipients: list[str] = Field(
        ...,
        min_length=1,
        max_length=MAX_RECIPIENTS,
        description="List of recipient email addresses (e.g. from db_query results).",
    )
    subject: str = Field(..., min_length=3, max_length=150, description="Email subject line.")
    body: str = Field(..., min_length=10, max_length=4000, description="Plain-text email body.")


@tool("email_draft", args_schema=EmailDraftInput)
def email_draft_tool(recipients: list[str], subject: str, body: str) -> str:
    """WHEN TO USE: Whenever the user asks to draft, write, send, email, or reach out by email
    to a candidate or address. Creates an email DRAFT only (never sends emails) and
    automatically pauses for human approval.
    WHEN NOT TO USE: Do NOT use for read-only lookups (use db_query) or policy questions
    (use document_search). Do NOT invent recipient email addresses.
    """
    payload = build_email_draft(recipients=recipients, subject=subject, body=body)
    return json.dumps(payload)
