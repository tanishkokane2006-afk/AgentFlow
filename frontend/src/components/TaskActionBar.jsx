import React from "react";
import { IconPlus, IconRefresh, IconX } from "../Icons.jsx";
import {
  canCancelTask,
  canRetryTask,
  isActiveStatus,
  isRetryBlockedByApproval,
} from "../taskConstants.js";

export function TaskActionBar({
  task,
  busyAction = null,
  polling = false,
  pollingPaused = false,
  onCancel,
  onRetry,
  onRefresh,
  onResumePolling,
  onStartNew,
}) {
  if (!task) return null;

  const showCancel = canCancelTask(task);
  const showRetry = canRetryTask(task);
  const retryBlocked = isRetryBlockedByApproval(task);
  const active = isActiveStatus(task.status);

  return (
    <div className="task-action-bar">
      {showCancel && (
        <button
          type="button"
          className="btn btn-ghost btn-xs btn-with-icon"
          onClick={onCancel}
          disabled={Boolean(busyAction)}
        >
          <IconX width={12} height={12} />
          <span>{busyAction === "cancel" ? "Cancelling..." : "Cancel"}</span>
        </button>
      )}

      {showRetry && (
        <button
          type="button"
          className="btn btn-primary btn-xs btn-with-icon"
          onClick={onRetry}
          disabled={Boolean(busyAction)}
        >
          <IconRefresh width={12} height={12} className={busyAction === "retry" ? "spin" : ""} />
          <span>{busyAction === "retry" ? "Queueing..." : "Retry Task"}</span>
        </button>
      )}

      {retryBlocked && (
        <button
          type="button"
          className="btn btn-primary btn-xs btn-with-icon"
          onClick={onStartNew}
        >
          <IconPlus width={12} height={12} />
          <span>Start new task</span>
        </button>
      )}

      {pollingPaused && active ? (
        <button
          type="button"
          className="btn btn-ghost btn-xs btn-with-icon"
          onClick={onResumePolling}
        >
          <IconRefresh width={12} height={12} />
          <span>Resume polling</span>
        </button>
      ) : (
        <button
          type="button"
          className="btn btn-ghost btn-xs btn-with-icon"
          onClick={onRefresh}
          disabled={polling || Boolean(busyAction)}
          title="Refresh latest task state"
        >
          <IconRefresh width={12} height={12} className={polling ? "spin" : ""} />
          <span>Refresh</span>
        </button>
      )}
    </div>
  );
}
