from __future__ import annotations

TASK_STATUSES: frozenset[str] = frozenset(
    {
        "pending",
        "queued",
        "running",
        "awaiting_approval",
        "completed",
        "rejected",
        "failed",
        "retrying",
        "cancelled",
    }
)

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "rejected", "failed", "cancelled"}
)

CANCELLABLE_STATUSES: frozenset[str] = frozenset(
    {"pending", "queued", "running", "retrying", "awaiting_approval"}
)

RETRYABLE_STATUSES: frozenset[str] = frozenset({"failed", "cancelled"})

# Explicit allowed state transitions.
# - "rejected" is preserved for backwards compatibility with existing human-rejected draft tasks.
# - "awaiting_approval" can transition to "queued" (Phase 3 async resume) or directly to
#   "running"/"rejected" (current synchronous approval compatibility).
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"queued", "cancelled", "failed"}),
    "queued": frozenset({"running", "cancelled", "failed"}),
    "running": frozenset({"awaiting_approval", "completed", "retrying", "failed", "cancelled"}),
    "awaiting_approval": frozenset({"queued", "running", "rejected", "cancelled", "failed"}),
    "retrying": frozenset({"queued", "running", "failed", "cancelled"}),
    "failed": frozenset({"queued"}),
    "cancelled": frozenset({"queued"}),
    "completed": frozenset(),
    "rejected": frozenset(),
}


class InvalidTransitionError(ValueError):
    """Raised when a task attempts a disallowed status transition."""

    def __init__(self, current: str, target: str) -> None:
        self.current = current
        self.target = target
        super().__init__(f"Invalid task status transition: '{current}' -> '{target}'.")


def can_transition(current: str, target: str) -> bool:
    allowed = ALLOWED_TRANSITIONS.get(current)
    return bool(allowed and target in allowed)


def validate_transition(current: str, target: str) -> None:
    if current not in TASK_STATUSES:
        raise InvalidTransitionError(current, target)
    if target not in TASK_STATUSES:
        raise InvalidTransitionError(current, target)
    if not can_transition(current, target):
        raise InvalidTransitionError(current, target)
