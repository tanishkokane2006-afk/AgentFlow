import React, { useEffect } from "react";
import { getTaskEvents, getTaskLogs, getTaskRetries } from "../api.js";
import { usePagedResource } from "../hooks/usePagedResource.js";
import { IconRefresh } from "../Icons.jsx";
import { StatusBadge } from "./StatusBadge.jsx";

function formatTimestamp(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function AuditPaginationFooter({ hasMore, loadingMore, onLoadMore }) {
  if (!hasMore) return null;
  return (
    <div className="audit-load-more">
      <button
        type="button"
        className="btn btn-ghost btn-xs"
        onClick={onLoadMore}
        disabled={loadingMore}
      >
        {loadingMore ? "Loading..." : "Load more"}
      </button>
    </div>
  );
}

function AuditPaneState({ loading, error, empty, emptyText, onRetry }) {
  if (loading) {
    return <p className="muted tiny">Loading...</p>;
  }
  if (error) {
    return (
      <div className="audit-error">
        <span className="tiny">{error}</span>
        <button type="button" className="btn btn-ghost btn-xs" onClick={onRetry}>
          Retry
        </button>
      </div>
    );
  }
  if (empty) {
    return <p className="muted tiny">{emptyText}</p>;
  }
  return null;
}

export function TaskAuditPanel({
  taskId,
  taskStatus,
  activeTab,
  onAuthError,
  onNotFound,
}) {
  const eventsRes = usePagedResource(
    ({ limit, cursor, signal }) => getTaskEvents(taskId, { limit, cursor, signal }),
    { limit: 25, onAuthError, onNotFound }
  );
  const logsRes = usePagedResource(
    ({ limit, cursor, signal }) => getTaskLogs(taskId, { limit, cursor, signal }),
    { limit: 25, onAuthError, onNotFound }
  );
  const retriesRes = usePagedResource(
    ({ limit, cursor, signal }) => getTaskRetries(taskId, { limit, cursor, signal }),
    { limit: 25, onAuthError, onNotFound }
  );

  // Reset cached audit lists whenever taskId changes.
  useEffect(() => {
    eventsRes.reset();
    logsRes.reset();
    retriesRes.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskId]);

  // Lazy-load the active audit tab on first open, and refresh quietly on status transitions.
  useEffect(() => {
    if (!taskId) return;
    if (activeTab === "events") {
      eventsRes.loadFirst({ silent: eventsRes.loadedOnce });
    } else if (activeTab === "logs") {
      logsRes.loadFirst({ silent: logsRes.loadedOnce });
    } else if (activeTab === "retries") {
      retriesRes.loadFirst({ silent: retriesRes.loadedOnce });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskId, taskStatus, activeTab]);

  if (activeTab === "events") {
    return (
      <div className="details-pane">
        <div className="audit-toolbar">
          <span className="section-label">Lifecycle Events</span>
          <button
            type="button"
            className="btn btn-ghost btn-xs btn-with-icon"
            onClick={() => eventsRes.loadFirst({ silent: false })}
            disabled={eventsRes.loading}
          >
            <IconRefresh width={12} height={12} className={eventsRes.loading ? "spin" : ""} />
            <span>Refresh</span>
          </button>
        </div>

        <AuditPaneState
          loading={eventsRes.loading && eventsRes.items.length === 0}
          error={eventsRes.error}
          empty={!eventsRes.loading && eventsRes.items.length === 0}
          emptyText="No lifecycle events recorded yet."
          onRetry={() => eventsRes.loadFirst({ silent: false })}
        />

        {eventsRes.items.length > 0 && (
          <ol className="step-list">
            {eventsRes.items.map((ev) => (
              <li key={ev.event_id}>
                <div className="step-top-row">
                  <span className="node-tag node-plan">{ev.event_type}</span>
                  <span className="step-time">
                    {ev.actor} · {formatTimestamp(ev.created_at)}
                  </span>
                </div>
                {(ev.from_status || ev.to_status) && (
                  <span className="step-msg tiny muted">
                    {ev.from_status || "none"} → {ev.to_status || "none"}
                  </span>
                )}
              </li>
            ))}
          </ol>
        )}

        <AuditPaginationFooter
          hasMore={eventsRes.hasMore}
          loadingMore={eventsRes.loadingMore}
          onLoadMore={eventsRes.loadMore}
        />
      </div>
    );
  }

  if (activeTab === "logs") {
    return (
      <div className="details-pane">
        <div className="audit-toolbar">
          <span className="section-label">Execution Logs</span>
          <button
            type="button"
            className="btn btn-ghost btn-xs btn-with-icon"
            onClick={() => logsRes.loadFirst({ silent: false })}
            disabled={logsRes.loading}
          >
            <IconRefresh width={12} height={12} className={logsRes.loading ? "spin" : ""} />
            <span>Refresh</span>
          </button>
        </div>

        <AuditPaneState
          loading={logsRes.loading && logsRes.items.length === 0}
          error={logsRes.error}
          empty={!logsRes.loading && logsRes.items.length === 0}
          emptyText="No worker execution logs recorded yet."
          onRetry={() => logsRes.loadFirst({ silent: false })}
        />

        {logsRes.items.length > 0 && (
          <ol className="step-list">
            {logsRes.items.map((entry) => (
              <li key={entry.log_id}>
                <div className="step-top-row">
                  <span className={`audit-level level-${entry.level}`}>{entry.level}</span>
                  <span className="step-time">
                    {entry.component}
                    {entry.attempt_number ? ` · #${entry.attempt_number}` : ""}
                    {" · "}
                    {formatTimestamp(entry.created_at)}
                  </span>
                </div>
                <span className="step-msg">{entry.message}</span>
              </li>
            ))}
          </ol>
        )}

        <AuditPaginationFooter
          hasMore={logsRes.hasMore}
          loadingMore={logsRes.loadingMore}
          onLoadMore={logsRes.loadMore}
        />
      </div>
    );
  }

  if (activeTab === "retries") {
    return (
      <div className="details-pane">
        <div className="audit-toolbar">
          <span className="section-label">Retry History</span>
          <button
            type="button"
            className="btn btn-ghost btn-xs btn-with-icon"
            onClick={() => retriesRes.loadFirst({ silent: false })}
            disabled={retriesRes.loading}
          >
            <IconRefresh width={12} height={12} className={retriesRes.loading ? "spin" : ""} />
            <span>Refresh</span>
          </button>
        </div>

        <AuditPaneState
          loading={retriesRes.loading && retriesRes.items.length === 0}
          error={retriesRes.error}
          empty={!retriesRes.loading && retriesRes.items.length === 0}
          emptyText="No failed attempts or retries recorded."
          onRetry={() => retriesRes.loadFirst({ silent: false })}
        />

        {retriesRes.items.length > 0 && (
          <ol className="step-list">
            {retriesRes.items.map((r) => (
              <li key={r.retry_id}>
                <div className="step-top-row">
                  <StatusBadge status={r.retry_kind === "terminal" ? "failed" : "retrying"} />
                  <span className="step-time">
                    Attempt {r.attempt_number} · {r.failure_type} · {formatTimestamp(r.created_at)}
                  </span>
                </div>
                <span className="step-msg break-any">{r.error_message}</span>
                {(r.backoff_seconds != null || r.next_retry_at) && (
                  <span className="muted tiny">
                    {r.backoff_seconds != null ? `Backoff: ${r.backoff_seconds}s` : ""}
                    {r.backoff_seconds != null && r.next_retry_at ? " · " : ""}
                    {r.next_retry_at ? `Next: ${formatTimestamp(r.next_retry_at)}` : ""}
                  </span>
                )}
              </li>
            ))}
          </ol>
        )}

        <AuditPaginationFooter
          hasMore={retriesRes.hasMore}
          loadingMore={retriesRes.loadingMore}
          onLoadMore={retriesRes.loadMore}
        />
      </div>
    );
  }

  return null;
}
