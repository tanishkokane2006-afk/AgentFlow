from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


TaskStatus = Literal[
    "pending",
    "running",
    "awaiting_approval",
    "completed",
    "rejected",
    "failed",
]

DraftStatus = Literal["pending_approval", "approved", "rejected"]


class TaskCreateRequest(BaseModel):
    prompt: str = Field(..., min_length=3, max_length=2000, description="Business task in plain English")
    session_id: str | None = Field(
        default=None,
        max_length=100,
        description="Optional session id for conversation memory across tasks",
    )

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 3:
            raise ValueError("Task prompt must contain at least 3 non-whitespace characters.")
        return cleaned

    @field_validator("session_id")
    @classmethod
    def clean_session_id(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ApprovalRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500, description="Optional reviewer note")


class StepLog(BaseModel):
    step: int
    node: str
    message: str
    timestamp: str


class ToolCallLog(BaseModel):
    call_id: str
    tool_name: str
    arguments: dict[str, Any]
    status: Literal["ok", "error", "pending_approval", "approved", "rejected"]
    result_preview: str
    duration_ms: int
    timestamp: str


class EmailDraft(BaseModel):
    draft_id: str
    task_id: str
    recipients: list[str]
    subject: str
    body: str
    status: DraftStatus
    note: str | None = None
    created_at: str
    updated_at: str


class AuthCredentialsRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=6, max_length=256)

    @field_validator("email")
    @classmethod
    def clean_email(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1]:
            raise ValueError("Please provide a valid email address.")
        return cleaned


class AuthUserResponse(BaseModel):
    id: str
    email: str


class AuthTokenResponse(BaseModel):
    access_token: str | None = None
    refresh_token: str | None = None
    user: AuthUserResponse | None = None
    message: str | None = None


class TaskResponse(BaseModel):
    task_id: str
    session_id: str
    user_id: str | None = None
    prompt: str
    status: TaskStatus
    plan: list[str] = Field(default_factory=list)
    steps: list[StepLog] = Field(default_factory=list)
    tool_calls: list[ToolCallLog] = Field(default_factory=list)
    pending_draft: EmailDraft | None = None
    result: str | None = None
    error: str | None = None
    step_count: int = 0
    max_steps: int = 8
    created_at: str
    updated_at: str


class TaskSummary(BaseModel):
    task_id: str
    session_id: str
    prompt: str
    status: TaskStatus
    step_count: int
    has_pending_draft: bool = False
    created_at: str
    updated_at: str


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database: Literal["ok", "error"]
    ollama: Literal["ok", "error"]
    ollama_model: str
    embed_model: str
    model_available: bool
    embed_model_available: bool
    details: dict[str, Any] = Field(default_factory=dict)
