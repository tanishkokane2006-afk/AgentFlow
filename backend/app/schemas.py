from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


TaskStatus = Literal[
    "pending",
    "queued",
    "running",
    "awaiting_approval",
    "completed",
    "rejected",
    "failed",
    "retrying",
    "cancelled",
]

DraftStatus = Literal["pending_approval", "approved", "rejected"]


class TaskCreateRequest(BaseModel):
    prompt: str = Field(..., min_length=3, max_length=2000, description="Business task in plain English")
    session_id: str | None = Field(
        default=None,
        max_length=100,
        description="Optional session id for conversation memory across tasks",
    )
    idempotency_key: str | None = Field(
        default=None,
        max_length=128,
        description="Optional client-supplied idempotency key to prevent duplicate task creation",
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

    @field_validator("idempotency_key")
    @classmethod
    def clean_idempotency_key(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class ApprovalRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500, description="Optional reviewer note")
    idempotency_key: str | None = Field(
        default=None,
        max_length=128,
        description="Optional idempotency key for duplicate approve/reject retries",
    )

    @field_validator("idempotency_key")
    @classmethod
    def clean_approval_idem_key(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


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
    idempotency_key: str | None = None
    attempt_count: int = 0
    max_attempts: int = 3
    worker_id: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    next_retry_at: str | None = None
    failure_type: str | None = None
    last_error: str | None = None
    pending_decision: Literal["approved", "rejected"] | None = None
    approval_note: str | None = None
    approval_decided_at: str | None = None
    approval_decided_by: str | None = None
    approval_idempotency_key: str | None = None
    draft_audit_version: int = 0
    task_version: int = 1
    queued_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    cancelled_at: str | None = None
    created_at: str
    updated_at: str


class TaskSummary(BaseModel):
    task_id: str
    session_id: str
    prompt: str
    status: TaskStatus
    step_count: int
    attempt_count: int = 0
    has_pending_draft: bool = False
    created_at: str
    updated_at: str


class TaskPageResponse(BaseModel):
    items: list[TaskSummary] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class TaskEventResponse(BaseModel):
    event_id: str
    task_id: str
    user_id: str | None = None
    event_type: str
    from_status: str | None = None
    to_status: str | None = None
    actor: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class TaskEventPageResponse(BaseModel):
    items: list[TaskEventResponse] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class TaskExecutionLogResponse(BaseModel):
    log_id: int
    task_id: str
    attempt_number: int | None = None
    worker_id: str | None = None
    level: Literal["debug", "info", "warning", "error"]
    component: str
    message: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class TaskExecutionLogPageResponse(BaseModel):
    items: list[TaskExecutionLogResponse] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class TaskRetryHistoryResponse(BaseModel):
    retry_id: int
    task_id: str
    attempt_number: int
    worker_id: str | None = None
    retry_kind: Literal["automatic", "terminal"]
    failure_type: Literal["transient", "timeout", "permanent"]
    error_message: str
    backoff_seconds: float | None = None
    next_retry_at: str | None = None
    created_at: str


class TaskRetryHistoryPageResponse(BaseModel):
    items: list[TaskRetryHistoryResponse] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database: Literal["ok", "error"]
    ollama: Literal["ok", "error"]
    redis: Literal["ok", "disabled", "error"] = "disabled"
    ollama_model: str
    embed_model: str
    model_available: bool
    embed_model_available: bool
    details: dict[str, Any] = Field(default_factory=dict)
