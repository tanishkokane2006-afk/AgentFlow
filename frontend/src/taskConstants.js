export const ACTIVE_STATUSES = new Set(["pending", "queued", "running", "retrying"]);
export const TERMINAL_STATUSES = new Set(["completed", "rejected", "failed", "cancelled"]);
export const CANCELLABLE_STATUSES = new Set([
  "pending",
  "queued",
  "running",
  "retrying",
  "awaiting_approval",
]);
export const RETRYABLE_STATUSES = new Set(["failed", "cancelled"]);

export const STATUS_LABELS = {
  pending: "Pending",
  queued: "Queued",
  running: "Running",
  retrying: "Retrying",
  awaiting_approval: "Needs Approval",
  completed: "Completed",
  rejected: "Discarded",
  failed: "Failed",
  cancelled: "Cancelled",
  ok: "OK",
  error: "Error",
  degraded: "Degraded",
  disabled: "Disabled",
  pending_approval: "Waiting",
  approved: "Approved",
};

export const FILTER_OPTIONS = [
  { id: "all", label: "All", apiStatus: null },
  { id: "active", label: "Active", apiStatus: null },
  { id: "awaiting_approval", label: "Waiting", apiStatus: "awaiting_approval" },
  { id: "completed", label: "Done", apiStatus: "completed" },
  { id: "issues", label: "Issues", apiStatus: null },
];

export function isActiveStatus(status) {
  return ACTIVE_STATUSES.has(status);
}

export function isTerminalStatus(status) {
  return TERMINAL_STATUSES.has(status);
}

export function isRetryBlockedByApproval(task) {
  return Boolean(task && task.status === "cancelled" && task.pending_decision != null);
}

export function canCancelTask(task) {
  return Boolean(task && CANCELLABLE_STATUSES.has(task.status));
}

export function canRetryTask(task) {
  return Boolean(task && RETRYABLE_STATUSES.has(task.status) && !isRetryBlockedByApproval(task));
}

export function isResumingApproval(task) {
  return Boolean(task && isActiveStatus(task.status) && task.pending_decision != null);
}

/**
 * Guards UI state against stale out-of-order responses using monotonic task_version
 * (falling back to updated_at when task_version ties or is absent).
 */
export function isNewerOrEqualTask(current, incoming) {
  if (!incoming) return false;
  if (!current || current.task_id !== incoming.task_id) return true;

  const curVer = Number.isFinite(current.task_version) ? Number(current.task_version) : null;
  const incVer = Number.isFinite(incoming.task_version) ? Number(incoming.task_version) : null;
  if (curVer !== null && incVer !== null && curVer !== incVer) {
    return incVer > curVer;
  }

  const curTs = current.updated_at ? Date.parse(current.updated_at) : NaN;
  const incTs = incoming.updated_at ? Date.parse(incoming.updated_at) : NaN;
  if (!Number.isNaN(curTs) && !Number.isNaN(incTs)) {
    return incTs >= curTs;
  }
  return true;
}

export function generateIdempotencyKey() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}
