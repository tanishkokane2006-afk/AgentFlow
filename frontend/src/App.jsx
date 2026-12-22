import React, { useEffect, useState } from "react";
import {
  approveTask,
  createTask,
  getHealth,
  getTask,
  listTasks,
  rejectTask,
} from "./api.js";

const EXAMPLES = [
  "Shortlist candidates with Python skills and CGPA above 7.5, then draft an email to them",
  "Generate a report of open job postings",
  "What is our candidate email outreach and interview process policy?",
];

function makeSessionId() {
  return `sess_${Math.random().toString(36).slice(2, 10)}`;
}

function StatusBadge({ status }) {
  const labelMap = {
    pending: "Pending",
    running: "Running",
    awaiting_approval: "Awaiting Approval",
    completed: "Completed",
    rejected: "Rejected",
    failed: "Failed",
    ok: "OK",
    error: "Error",
    degraded: "Degraded",
    pending_approval: "Pending Approval",
    approved: "Approved",
  };
  return <span className={`badge badge-${status}`}>{labelMap[status] || status}</span>;
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return iso;
  }
}

export default function App() {
  const [health, setHealth] = useState(null);
  const [tasks, setTasks] = useState([]);
  const [selectedTask, setSelectedTask] = useState(null);
  const [prompt, setPrompt] = useState("");
  const [sessionId, setSessionId] = useState(() => makeSessionId());
  const [reviewNote, setReviewNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [deciding, setDeciding] = useState(false);
  const [errorBanner, setErrorBanner] = useState("");

  async function refreshHealth() {
    try {
      const h = await getHealth();
      setHealth(h);
    } catch {
      setHealth({ status: "error", mongodb: "error", ollama: "error" });
    }
  }

  async function refreshTasks(selectId = null) {
    try {
      const list = await listTasks(30);
      setTasks(list);
      if (selectId) {
        const full = await getTask(selectId);
        setSelectedTask(full);
      }
    } catch (err) {
      setErrorBanner(err.message);
    }
  }

  useEffect(() => {
    refreshHealth();
    refreshTasks();
  }, []);

  async function handleSelectTask(taskId) {
    setErrorBanner("");
    setReviewNote("");
    try {
      const full = await getTask(taskId);
      setSelectedTask(full);
    } catch (err) {
      setErrorBanner(err.message);
    }
  }

  async function handleSubmit(e) {
    e.preventDefault();
    const trimmed = prompt.trim();
    if (trimmed.length < 3) {
      setErrorBanner("Please enter a task (at least 3 characters).");
      return;
    }
    setErrorBanner("");
    setSubmitting(true);
    setReviewNote("");
    try {
      const created = await createTask(trimmed, sessionId);
      setSelectedTask(created);
      setPrompt("");
      await refreshTasks();
    } catch (err) {
      setErrorBanner(err.message);
    } finally {
      setSubmitting(false);
    }
  }

  async function handleDecision(decision) {
    if (!selectedTask) return;
    setErrorBanner("");
    setDeciding(true);
    try {
      const fn = decision === "approve" ? approveTask : rejectTask;
      const updated = await fn(selectedTask.task_id, reviewNote.trim());
      setSelectedTask(updated);
      setReviewNote("");
      await refreshTasks();
    } catch (err) {
      setErrorBanner(err.message);
    } finally {
      setDeciding(false);
    }
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <div className="logo-mark">AF</div>
          <div>
            <h1>AgentFlow</h1>
            <p className="subtitle">Local Agentic AI Workflow Assistant</p>
          </div>
        </div>

        <div className="health-group">
          <div className="health-item">
            <span>API</span>
            <StatusBadge status={health?.status || "pending"} />
          </div>
          <div className="health-item">
            <span>MongoDB</span>
            <StatusBadge status={health?.mongodb || "pending"} />
          </div>
          <div className="health-item">
            <span>Ollama</span>
            <StatusBadge status={health?.ollama || "pending"} />
          </div>
          {health?.ollama_model && (
            <span className="model-chip" title="Configured Ollama chat model">
              {health.ollama_model}
            </span>
          )}
          <button className="btn btn-ghost btn-sm" onClick={refreshHealth} type="button">
            Refresh
          </button>
        </div>
      </header>

      {errorBanner && (
        <div className="alert-banner" role="alert">
          <span>{errorBanner}</span>
          <button className="btn-close" onClick={() => setErrorBanner("")} type="button">
            ×
          </button>
        </div>
      )}

      <main className="layout">
        <aside className="sidebar">
          <div className="panel-header">
            <h2>Past Tasks</h2>
            <button className="btn btn-ghost btn-sm" onClick={() => refreshTasks()} type="button">
              Reload
            </button>
          </div>

          {tasks.length === 0 ? (
            <p className="muted empty-copy">No tasks yet. Submit your first business task on the right.</p>
          ) : (
            <ul className="task-list">
              {tasks.map((t) => {
                const active = selectedTask?.task_id === t.task_id;
                return (
                  <li key={t.task_id}>
                    <button
                      type="button"
                      className={`task-item ${active ? "active" : ""}`}
                      onClick={() => handleSelectTask(t.task_id)}
                    >
                      <div className="task-item-top">
                        <StatusBadge status={t.status} />
                        <span className="task-time">{formatTime(t.created_at)}</span>
                      </div>
                      <p className="task-item-prompt">{t.prompt}</p>
                      <div className="task-item-meta">
                        <span>{t.step_count} step(s)</span>
                        {t.has_pending_draft && <span className="draft-dot">Draft waiting</span>}
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </aside>

        <section className="workspace">
          <form className="card composer" onSubmit={handleSubmit}>
            <div className="composer-header">
              <h2>New Workflow Task</h2>
              <div className="session-control">
                <label htmlFor="session-id">Session:</label>
                <input
                  id="session-id"
                  type="text"
                  value={sessionId}
                  onChange={(e) => setSessionId(e.target.value)}
                  className="session-input"
                  maxLength={100}
                />
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => setSessionId(makeSessionId())}
                >
                  New
                </button>
              </div>
            </div>

            <textarea
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder="Describe a business task in plain English..."
              rows={3}
              maxLength={2000}
              disabled={submitting}
            />

            <div className="examples-row">
              {EXAMPLES.map((ex) => (
                <button
                  key={ex}
                  type="button"
                  className="chip"
                  onClick={() => setPrompt(ex)}
                  disabled={submitting}
                >
                  {ex}
                </button>
              ))}
            </div>

            <div className="composer-actions">
              <span className="muted tiny">
                Read-only DB queries • Local vector search • Email drafts require your approval
              </span>
              <button className="btn btn-primary" type="submit" disabled={submitting}>
                {submitting ? "Running Agent..." : "Run Task"}
              </button>
            </div>
          </form>

          {submitting && (
            <div className="card running-card">
              <div className="spinner" />
              <div>
                <strong>AgentFlow is planning and calling tools...</strong>
                <p className="muted tiny">
                  Local model inference can take a few seconds on the first run.
                </p>
              </div>
            </div>
          )}

          {selectedTask && !submitting && (
            <div className="task-detail">
              <div className="card">
                <div className="detail-header">
                  <div>
                    <span className="muted tiny mono">{selectedTask.task_id}</span>
                    <h2>{selectedTask.prompt}</h2>
                  </div>
                  <StatusBadge status={selectedTask.status} />
                </div>
                <div className="detail-meta">
                  <span>Session: <code className="mono">{selectedTask.session_id}</code></span>
                  <span>Steps used: {selectedTask.step_count} / {selectedTask.max_steps}</span>
                  <span>Updated: {formatTime(selectedTask.updated_at)}</span>
                </div>
              </div>

              {selectedTask.status === "awaiting_approval" && selectedTask.pending_draft && (
                <div className="card approval-card">
                  <div className="approval-header">
                    <div>
                      <h3>Human Approval Required</h3>
                      <p className="muted tiny">
                        Review this email DRAFT before finalizing. AgentFlow never sends emails.
                      </p>
                    </div>
                    <StatusBadge status="pending_approval" />
                  </div>

                  <div className="draft-box">
                    <div className="draft-row">
                      <span className="draft-label">To:</span>
                      <span>{selectedTask.pending_draft.recipients.join(", ")}</span>
                    </div>
                    <div className="draft-row">
                      <span className="draft-label">Subject:</span>
                      <strong>{selectedTask.pending_draft.subject}</strong>
                    </div>
                    <div className="draft-body">{selectedTask.pending_draft.body}</div>
                  </div>

                  <input
                    type="text"
                    className="note-input"
                    placeholder="Optional reviewer note (e.g. Approved for outreach or Needs tone edit)"
                    value={reviewNote}
                    onChange={(e) => setReviewNote(e.target.value)}
                    maxLength={500}
                    disabled={deciding}
                  />

                  <div className="approval-actions">
                    <button
                      type="button"
                      className="btn btn-danger"
                      onClick={() => handleDecision("reject")}
                      disabled={deciding}
                    >
                      {deciding ? "Processing..." : "Reject & Discard"}
                    </button>
                    <button
                      type="button"
                      className="btn btn-success"
                      onClick={() => handleDecision("approve")}
                      disabled={deciding}
                    >
                      {deciding ? "Processing..." : "Approve Draft"}
                    </button>
                  </div>
                </div>
              )}

              {selectedTask.status === "completed" && selectedTask.pending_draft && (
                <div className="card draft-final-card">
                  <div className="panel-header">
                    <h3>Finalized Email Draft (Not Sent)</h3>
                    <StatusBadge status={selectedTask.pending_draft.status} />
                  </div>
                  <div className="draft-box">
                    <div className="draft-row">
                      <span className="draft-label">To:</span>
                      <span>{selectedTask.pending_draft.recipients.join(", ")}</span>
                    </div>
                    <div className="draft-row">
                      <span className="draft-label">Subject:</span>
                      <strong>{selectedTask.pending_draft.subject}</strong>
                    </div>
                    <div className="draft-body">{selectedTask.pending_draft.body}</div>
                  </div>
                </div>
              )}

              {selectedTask.error && (
                <div className="card error-card">
                  <h3>Error</h3>
                  <p>{selectedTask.error}</p>
                </div>
              )}

              {selectedTask.result && (
                <div className="card">
                  <h3>Final Result</h3>
                  <pre className="result-text">{selectedTask.result}</pre>
                </div>
              )}

              <div className="grid-two">
                <div className="card">
                  <h3>Plan & Execution Trace</h3>
                  {selectedTask.plan?.length > 0 && (
                    <div className="plan-box">
                      <span className="section-label">Plan</span>
                      <ol>
                        {selectedTask.plan.map((p, idx) => (
                          <li key={idx}>{p}</li>
                        ))}
                      </ol>
                    </div>
                  )}
                  <div className="section-label">Steps</div>
                  {selectedTask.steps?.length ? (
                    <ol className="step-list">
                      {selectedTask.steps.map((s) => (
                        <li key={s.step}>
                          <span className="node-tag">{s.node}</span>
                          <span className="step-msg">{s.message}</span>
                          <span className="step-time">{formatTime(s.timestamp)}</span>
                        </li>
                      ))}
                    </ol>
                  ) : (
                    <p className="muted tiny">No execution steps logged.</p>
                  )}
                </div>

                <div className="card">
                  <h3>Tool-Call Log</h3>
                  {selectedTask.tool_calls?.length ? (
                    <div className="tool-list">
                      {selectedTask.tool_calls.map((tc) => (
                        <details key={tc.call_id} className="tool-item" open>
                          <summary>
                            <span className="tool-name mono">{tc.tool_name}</span>
                            <span className="tool-meta">
                              <StatusBadge status={tc.status} />
                              <span className="muted tiny">{tc.duration_ms}ms</span>
                            </span>
                          </summary>
                          <div className="tool-body">
                            <div className="section-label">Arguments</div>
                            <pre className="code-block">
                              {JSON.stringify(tc.arguments, null, 2)}
                            </pre>
                            <div className="section-label">Result Preview</div>
                            <pre className="code-block">{tc.result_preview}</pre>
                          </div>
                        </details>
                      ))}
                    </div>
                  ) : (
                    <p className="muted tiny">No tools were called for this task.</p>
                  )}
                </div>
              </div>
            </div>
          )}

          {!selectedTask && !submitting && (
            <div className="card welcome-card">
              <h3>Ready when you are</h3>
              <p className="muted">
                Type a plain-English task above or pick one of the example chips. You will see the
                agent&apos;s plan, tool calls, execution trace, and any email draft approval pause right here.
              </p>
            </div>
          )}
        </section>
      </main>
    </div>
  );
}
