import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  approveTask,
  clearStoredToken,
  createTask,
  getHealth,
  getMe,
  getStoredToken,
  getTask,
  listTasks,
  loginUser,
  rejectTask,
  setStoredToken,
  signupUser,
} from "./api.js";
import {
  IconCheck,
  IconChevron,
  IconCopy,
  IconDatabase,
  IconFileText,
  IconMail,
  IconMenu,
  IconMoon,
  IconPlus,
  IconRefresh,
  IconSearch,
  IconSend,
  IconSparkles,
  IconSun,
  IconX,
} from "./Icons.jsx";

const STARTERS = [
  {
    label: "Open job postings",
    desc: "See all active roles and requirements",
    icon: IconDatabase,
    prompt: "List all open job postings.",
  },
  {
    label: "Hiring & outreach policy",
    desc: "Check interview rounds or email rules",
    icon: IconFileText,
    prompt: "What is our policy on automated outreach emails to candidates?",
  },
  {
    label: "Shortlist & draft email",
    desc: "Find matching candidates and prep a draft",
    icon: IconMail,
    prompt:
      "Find candidates with Python skills and CGPA above 8.5, then draft an interview invitation email to them.",
  },
];

const PIPELINE_NODES = [
  { id: "route_intent", label: "Router" },
  { id: "plan", label: "Plan" },
  { id: "agent", label: "Agent" },
  { id: "tools", label: "Tools" },
  { id: "approval_gate", label: "Approval" },
  { id: "respond", label: "Respond" },
];

const STATUS_LABELS = {
  pending: "Checking",
  running: "Running",
  awaiting_approval: "Needs Approval",
  completed: "Completed",
  rejected: "Discarded",
  failed: "Failed",
  ok: "OK",
  error: "Error",
  degraded: "Degraded",
  pending_approval: "Waiting",
  approved: "Approved",
};

const FILTER_OPTIONS = [
  { id: "all", label: "All" },
  { id: "awaiting_approval", label: "Waiting" },
  { id: "completed", label: "Done" },
  { id: "failed", label: "Issues" },
];

function makeSessionId() {
  return `sess_${Math.random().toString(36).slice(2, 10)}`;
}

function getInitialTheme() {
  try {
    const saved = localStorage.getItem("agentflow-theme");
    if (saved === "dark" || saved === "light") return saved;
  } catch {
    // ignore storage errors
  }
  if (typeof window !== "undefined" && window.matchMedia?.("(prefers-color-scheme: dark)").matches) {
    return "dark";
  }
  return "light";
}

function formatTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

function formatJsonPreview(raw) {
  if (raw == null) return "";
  if (typeof raw === "object") {
    try {
      return JSON.stringify(raw, null, 2);
    } catch {
      return String(raw);
    }
  }
  const text = String(raw);
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

function renderInline(line, keyPrefix) {
  const parts = String(line).split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return <strong key={`${keyPrefix}-b-${i}`}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return (
        <code key={`${keyPrefix}-c-${i}`} className="inline-code">
          {part.slice(1, -1)}
        </code>
      );
    }
    return <React.Fragment key={`${keyPrefix}-t-${i}`}>{part}</React.Fragment>;
  });
}

function isTableSeparator(line) {
  return /^\|?[\s:]*-{2,}[\s:]*(\|[\s:]*-{2,}[\s:]*)+\|?$/.test(line.trim());
}

function splitTableRow(line) {
  const cleaned = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return cleaned.split("|").map((cell) => cell.trim());
}

// Automatically turns legacy "- **Key**: val, **Key**: val" bullet walls into clean structured rows.
function parseKvBulletWall(items) {
  if (items.length < 2) return null;
  const pairRe = /\*\*([^*:]+?):?\*\*\s*:?\s*([^,]+(?:,(?!\s*\*\*)[^,]+)*)/g;
  const parsedRows = [];
  const headerOrder = [];
  const seenHeaders = new Set();

  for (const item of items) {
    const matches = [...item.matchAll(pairRe)];
    if (matches.length < 3) return null;
    const row = {};
    for (const m of matches) {
      const key = m[1].trim().replace(/:$/, "");
      const val = m[2].trim().replace(/[,\s]+$/, "");
      row[key] = val;
      if (!seenHeaders.has(key)) {
        seenHeaders.add(key);
        headerOrder.push(key);
      }
    }
    parsedRows.push(row);
  }

  return {
    headers: headerOrder,
    rows: parsedRows.map((r) => headerOrder.map((h) => r[h] || "—")),
  };
}

function compactHeaderLabel(header) {
  return header
    .replace(/^Job Posting Code$/i, "Code")
    .replace(/^Employment Type$/i, "Type")
    .replace(/^Skills Required$/i, "Skills")
    .replace(/^Minimum CGPA$/i, "Min CGPA")
    .replace(/^Experience Months$/i, "Exp (mo)");
}

function renderCellValue(header, value) {
  const h = header.toLowerCase();
  const v = String(value || "").trim();
  if (!v || v === "—") return <span className="muted">—</span>;

  if (h.includes("code")) {
    return <code className="table-code">{v}</code>;
  }
  if (h === "type" || h.includes("employment") || h === "status") {
    const tone =
      v.toLowerCase() === "open"
        ? "green"
        : v.toLowerCase() === "closed"
          ? "red"
          : v.toLowerCase().includes("intern")
            ? "indigo"
            : "blue";
    return <span className={`table-pill tone-${tone}`}>{v}</span>;
  }
  if (h.includes("location") && v.toLowerCase() === "remote") {
    return <span className="table-pill tone-green">Remote</span>;
  }
  if (h.includes("skill")) {
    const skills = v.split(",").map((s) => s.trim()).filter(Boolean);
    if (skills.length > 1) {
      return (
        <div className="table-skills">
          {skills.map((s) => (
            <span key={s} className="skill-tag">
              {s}
            </span>
          ))}
        </div>
      );
    }
  }
  if (h.includes("title") || h === "name") {
    return <strong className="cell-title">{renderInline(v, `ct-${v}`)}</strong>;
  }
  return renderInline(v, `cv-${h}-${v}`);
}

function DataTable({ headers, rows, keyPrefix }) {
  return (
    <div className="md-table-wrap" role="region" aria-label="Structured results table">
      <table className="md-table">
        <thead>
          <tr>
            {headers.map((h, i) => (
              <th key={`${keyPrefix}-h-${i}`}>{compactHeaderLabel(h)}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((cells, rIdx) => (
            <tr key={`${keyPrefix}-r-${rIdx}`}>
              {headers.map((h, cIdx) => (
                <td key={`${keyPrefix}-c-${rIdx}-${cIdx}`}>
                  {renderCellValue(h, cells[cIdx])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function FormattedResult({ text }) {
  if (!text) return null;
  const lines = String(text).split(/\r?\n/);
  const blocks = [];
  let listItems = [];
  let listType = null;
  let i = 0;

  function flushList() {
    if (!listItems.length) return;
    const key = `list-${blocks.length}`;
    const kvTable = parseKvBulletWall(listItems);
    if (kvTable) {
      blocks.push(
        <DataTable
          key={`${key}-tbl`}
          headers={kvTable.headers}
          rows={kvTable.rows}
          keyPrefix={key}
        />
      );
    } else {
      const Tag = listType === "ol" ? "ol" : "ul";
      blocks.push(
        <Tag key={key} className="md-list">
          {listItems.map((item, idx) => (
            <li key={idx}>{renderInline(item, `${key}-${idx}`)}</li>
          ))}
        </Tag>
      );
    }
    listItems = [];
    listType = null;
  }

  while (i < lines.length) {
    const rawLine = lines[i];
    const line = rawLine.trim();

    if (!line) {
      flushList();
      i += 1;
      continue;
    }

    // Fenced code block
    if (line.startsWith("```")) {
      flushList();
      const codeLines = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push(
        <pre key={`code-${i}`} className="code-block md-code-block">
          {codeLines.join("\n")}
        </pre>
      );
      continue;
    }

    // Markdown table
    if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      flushList();
      const headers = splitTableRow(line);
      const rows = [];
      i += 2;
      while (i < lines.length && lines[i].trim().includes("|") && !isTableSeparator(lines[i])) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      blocks.push(
        <DataTable
          key={`tbl-${blocks.length}`}
          headers={headers}
          rows={rows}
          keyPrefix={`tbl-${blocks.length}`}
        />
      );
      continue;
    }

    // Horizontal rule
    if (/^-{3,}$|^\*{3,}$/.test(line)) {
      flushList();
      blocks.push(<hr key={`hr-${i}`} className="md-hr" />);
      i += 1;
      continue;
    }

    const ulMatch = line.match(/^[-*•]\s+(.*)$/);
    const olMatch = line.match(/^\d+\.\s+(.*)$/);
    const hMatch = line.match(/^#{1,4}\s+(.*)$/);

    if (ulMatch) {
      if (listType && listType !== "ul") flushList();
      listType = "ul";
      listItems.push(ulMatch[1]);
    } else if (olMatch) {
      if (listType && listType !== "ol") flushList();
      listType = "ol";
      listItems.push(olMatch[1]);
    } else if (hMatch) {
      flushList();
      blocks.push(
        <h4 key={`h-${i}`} className="md-heading">
          {renderInline(hMatch[1], `h-${i}`)}
        </h4>
      );
    } else {
      flushList();
      blocks.push(
        <p key={`p-${i}`} className="md-paragraph">
          {renderInline(line, `p-${i}`)}
        </p>
      );
    }
    i += 1;
  }
  flushList();

  return <div className="formatted-result">{blocks}</div>;
}

function StatusBadge({ status, pulse = false }) {
  return (
    <span className={`badge badge-${status || "pending"}`}>
      <span className={`status-dot ${pulse ? "pulse" : ""}`} />
      <span>{STATUS_LABELS[status] || status}</span>
    </span>
  );
}

function CopyButton({ value, label = "Copy", onCopied, className = "" }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy(e) {
    e.stopPropagation();
    if (!value) return;
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      onCopied?.("Copied");
      setTimeout(() => setCopied(false), 1500);
    } catch {
      onCopied?.("Copy unavailable");
    }
  }

  return (
    <button
      type="button"
      className={`btn-copy ${copied ? "copied" : ""} ${className}`}
      onClick={handleCopy}
      title={label}
      aria-label={label}
    >
      {copied ? <IconCheck width={13} height={13} /> : <IconCopy width={13} height={13} />}
      <span>{copied ? "Copied" : label}</span>
    </button>
  );
}

function PipelineStepper({ steps = [], status }) {
  const visited = new Set((steps || []).map((s) => s.node));
  const nudged = visited.has("router_nudge");

  return (
    <div className="pipeline-wrap">
      <div className="pipeline-track" aria-label="Workflow execution pipeline">
        {PIPELINE_NODES.map((node, idx) => {
          const isVisited = visited.has(node.id);
          const isWaiting = node.id === "approval_gate" && status === "awaiting_approval";
          const isLast = idx === PIPELINE_NODES.length - 1;
          return (
            <React.Fragment key={node.id}>
              <div className={`pipe-node ${isVisited ? "done" : ""} ${isWaiting ? "waiting" : ""}`}>
                <span className="pipe-dot">{isVisited ? "✓" : idx + 1}</span>
                <span className="pipe-label">{node.label}</span>
              </div>
              {!isLast && <span className={`pipe-line ${isVisited ? "active" : ""}`} />}
            </React.Fragment>
          );
        })}
      </div>
      {nudged && <span className="nudge-pill">Auto-retried</span>}
    </div>
  );
}

function DraftPreview({ draft, onCopied }) {
  return (
    <div className="draft-box">
      <div className="draft-row">
        <span className="draft-label">To</span>
        <div className="recipient-pills">
          {(draft.recipients || []).map((email) => (
            <span key={email} className="recipient-pill">
              {email}
            </span>
          ))}
        </div>
      </div>
      <div className="draft-row">
        <span className="draft-label">Subject</span>
        <strong className="draft-value">{draft.subject}</strong>
      </div>
      <div className="draft-body-wrap">
        <div className="draft-body-header">
          <span className="section-label">Message</span>
          <CopyButton value={draft.body} label="Copy" onCopied={onCopied} />
        </div>
        <div className="draft-body">{draft.body}</div>
      </div>
    </div>
  );
}

export default function App() {
  const [theme, setTheme] = useState(getInitialTheme);
  const [authReady, setAuthReady] = useState(false);
  const [user, setUser] = useState(null);
  const [authMode, setAuthMode] = useState("login");
  const [authEmail, setAuthEmail] = useState("");
  const [authPassword, setAuthPassword] = useState("");
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState("");
  const [authNotice, setAuthNotice] = useState("");
  const [health, setHealth] = useState(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [statusOpen, setStatusOpen] = useState(false);
  const [tasks, setTasks] = useState([]);
  const [tasksLoading, setTasksLoading] = useState(false);
  const [selectedTask, setSelectedTask] = useState(null);
  const [prompt, setPrompt] = useState("");
  const [sessionId, setSessionId] = useState(() => makeSessionId());
  const [reviewNote, setReviewNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [deciding, setDeciding] = useState(false);
  const [errorBanner, setErrorBanner] = useState("");
  const [toast, setToast] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [detailsTab, setDetailsTab] = useState("trace");
  const [expandedTools, setExpandedTools] = useState({});

  const textareaRef = useRef(null);
  const toastTimerRef = useRef(null);
  const statusMenuRef = useRef(null);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      localStorage.setItem("agentflow-theme", theme);
    } catch {
      // ignore storage errors
    }
  }, [theme]);

  useEffect(() => {
    function onKey(e) {
      if (e.key === "Escape") {
        setDrawerOpen(false);
        setStatusOpen(false);
      }
    }
    function onClickOutside(e) {
      if (statusMenuRef.current && !statusMenuRef.current.contains(e.target)) {
        setStatusOpen(false);
      }
    }
    window.addEventListener("keydown", onKey);
    window.addEventListener("mousedown", onClickOutside);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("mousedown", onClickOutside);
    };
  }, []);

  function showToast(msg) {
    setToast(msg);
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    toastTimerRef.current = setTimeout(() => setToast(""), 2200);
  }

  async function refreshHealth() {
    setHealthLoading(true);
    try {
      const h = await getHealth();
      setHealth(h);
    } catch {
      setHealth({ status: "error", database: "error", ollama: "error" });
    } finally {
      setHealthLoading(false);
    }
  }

  async function refreshTasks() {
    setTasksLoading(true);
    try {
      const list = await listTasks(50);
      setTasks(list);
    } catch (err) {
      if (err.status === 401) {
        clearStoredToken();
        setUser(null);
        setTasks([]);
        setSelectedTask(null);
      } else {
        setErrorBanner(err.message);
      }
    } finally {
      setTasksLoading(false);
    }
  }

  useEffect(() => {
    refreshHealth();
    const token = getStoredToken();
    if (!token) {
      setAuthReady(true);
      return;
    }
    getMe()
      .then((me) => {
        setUser(me);
        return refreshTasks();
      })
      .catch(() => {
        clearStoredToken();
        setUser(null);
      })
      .finally(() => setAuthReady(true));
  }, []);

  async function handleAuthSubmit(e) {
    e.preventDefault();
    setAuthError("");
    setAuthNotice("");
    setAuthBusy(true);
    try {
      const fn = authMode === "login" ? loginUser : signupUser;
      const res = await fn(authEmail.trim(), authPassword);
      if (res.access_token && res.user) {
        setStoredToken(res.access_token);
        setUser(res.user);
        setAuthPassword("");
        setSelectedTask(null);
        await refreshTasks();
      } else {
        setAuthNotice(res.message || "Check your email to confirm your account, then sign in.");
        setAuthMode("login");
      }
    } catch (err) {
      setAuthError(err.message);
    } finally {
      setAuthBusy(false);
    }
  }

  function handleLogout() {
    clearStoredToken();
    setUser(null);
    setTasks([]);
    setSelectedTask(null);
    setStatusOpen(false);
    setDrawerOpen(false);
  }

  function resetToolExpansion(task) {
    const next = {};
    (task?.tool_calls || []).forEach((tc, i) => {
      next[tc.call_id] = i === 0;
    });
    setExpandedTools(next);
  }

  function handleNewTask() {
    setSelectedTask(null);
    setSessionId(makeSessionId());
    setPrompt("");
    setReviewNote("");
    setErrorBanner("");
    setDetailsOpen(false);
    setDrawerOpen(false);
    setTimeout(() => textareaRef.current?.focus(), 0);
  }

  async function handleSelectTask(taskId) {
    setErrorBanner("");
    setReviewNote("");
    setDrawerOpen(false);
    setDetailsOpen(false);
    setDetailsTab("trace");
    try {
      const full = await getTask(taskId);
      setSelectedTask(full);
      resetToolExpansion(full);
    } catch (err) {
      if (err.status === 401) {
        handleLogout();
      } else {
        setErrorBanner(err.message);
      }
    }
  }

  function applyStarter(text) {
    setPrompt(text);
    setTimeout(() => textareaRef.current?.focus(), 0);
  }

  async function handleSubmit(e) {
    if (e) e.preventDefault();
    const trimmed = prompt.trim();
    if (trimmed.length < 3) {
      setErrorBanner("Enter a short task description first (at least 3 characters).");
      return;
    }
    setErrorBanner("");
    setSubmitting(true);
    setReviewNote("");
    setDetailsOpen(false);
    try {
      const created = await createTask(trimmed, sessionId);
      setSelectedTask(created);
      resetToolExpansion(created);
      setPrompt("");
      await refreshTasks();
      showToast(
        created.status === "awaiting_approval"
          ? "Draft ready for approval"
          : created.status === "failed"
            ? "Task stopped with an error"
            : "Done"
      );
    } catch (err) {
      if (err.status === 401) {
        handleLogout();
      } else {
        setErrorBanner(err.message);
      }
    } finally {
      setSubmitting(false);
    }
  }

  function handleComposerKeyDown(e) {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && !submitting) {
      handleSubmit(e);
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
      resetToolExpansion(updated);
      setReviewNote("");
      await refreshTasks();
      showToast(decision === "approve" ? "Draft approved (not sent)" : "Draft discarded");
    } catch (err) {
      if (err.status === 401) {
        handleLogout();
      } else {
        setErrorBanner(err.message);
      }
    } finally {
      setDeciding(false);
    }
  }

  const waitingCount = useMemo(
    () => tasks.filter((t) => t.status === "awaiting_approval").length,
    [tasks]
  );

  const filteredTasks = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return tasks.filter((t) => {
      if (statusFilter === "failed") {
        if (t.status !== "failed" && t.status !== "rejected") return false;
      } else if (statusFilter !== "all" && t.status !== statusFilter) {
        return false;
      }
      if (!q) return true;
      return String(t.prompt || "").toLowerCase().includes(q);
    });
  }, [tasks, searchQuery, statusFilter]);

  const systemStatus = health?.status || "pending";
  const systemLabel =
    systemStatus === "ok"
      ? "Ready"
      : systemStatus === "degraded"
        ? "Degraded"
        : systemStatus === "error"
          ? "Offline"
          : "Checking";

  const stepCount = selectedTask?.steps?.length || 0;
  const toolCount = selectedTask?.tool_calls?.length || 0;

  if (!authReady) {
    return (
      <div className="auth-screen">
        <div className="spinner" />
      </div>
    );
  }

  if (!user) {
    return (
      <div className="auth-screen">
        <div className="card auth-card">
          <div className="auth-brand">
            <span className="logo-mark" aria-hidden="true">
              <IconSparkles width={18} height={18} />
            </span>
            <div>
              <h1>AgentFlow</h1>
              <p className="muted tiny">Sign in to access tasks and approve email drafts.</p>
            </div>
          </div>

          <div className="view-tabs auth-tabs" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={authMode === "login"}
              className={`tab-btn ${authMode === "login" ? "active" : ""}`}
              onClick={() => {
                setAuthMode("login");
                setAuthError("");
                setAuthNotice("");
              }}
            >
              Sign in
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={authMode === "signup"}
              className={`tab-btn ${authMode === "signup" ? "active" : ""}`}
              onClick={() => {
                setAuthMode("signup");
                setAuthError("");
                setAuthNotice("");
              }}
            >
              Create account
            </button>
          </div>

          {authError && <div className="auth-alert error">{authError}</div>}
          {authNotice && <div className="auth-alert info">{authNotice}</div>}

          <form onSubmit={handleAuthSubmit} className="auth-form">
            <label className="auth-field">
              <span>Email</span>
              <input
                type="email"
                className="auth-input"
                value={authEmail}
                onChange={(e) => setAuthEmail(e.target.value)}
                placeholder="you@example.com"
                required
                autoComplete="email"
              />
            </label>
            <label className="auth-field">
              <span>Password</span>
              <input
                type="password"
                className="auth-input"
                value={authPassword}
                onChange={(e) => setAuthPassword(e.target.value)}
                placeholder="At least 6 characters"
                minLength={6}
                required
                autoComplete={authMode === "login" ? "current-password" : "new-password"}
              />
            </label>
            <button type="submit" className="btn btn-primary auth-submit" disabled={authBusy}>
              {authBusy ? "Please wait..." : authMode === "login" ? "Sign in" : "Create account"}
            </button>
          </form>

          <button
            type="button"
            className="btn-action-subtle auth-theme-btn"
            onClick={() => setTheme((prev) => (prev === "dark" ? "light" : "dark"))}
          >
            {theme === "dark" ? <IconSun width={14} height={14} /> : <IconMoon width={14} height={14} />}
            <span>{theme === "dark" ? "Light mode" : "Dark mode"}</span>
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-left">
          <button
            type="button"
            className="btn-icon mobile-only drawer-trigger"
            onClick={() => setDrawerOpen(true)}
            aria-label="Open task history"
          >
            <IconMenu />
            {waitingCount > 0 && <span className="notif-count">{waitingCount}</span>}
          </button>

          <button type="button" className="brand-btn" onClick={handleNewTask} title="New task">
            <span className="logo-mark" aria-hidden="true">
              <IconSparkles width={17} height={17} />
            </span>
            <span className="brand-title">AgentFlow</span>
          </button>
        </div>

        <div className="topbar-right">
          <div className="status-popover-wrap" ref={statusMenuRef}>
            <button
              type="button"
              className={`status-trigger status-${systemStatus}`}
              onClick={() => setStatusOpen((prev) => !prev)}
              aria-expanded={statusOpen}
              aria-haspopup="true"
            >
              <span className={`status-dot ${systemStatus === "ok" ? "pulse" : ""}`} />
              <span>{systemLabel}</span>
              <IconChevron width={13} height={13} className={`chevron ${statusOpen ? "rotated" : ""}`} />
            </button>

            {statusOpen && (
              <div className="status-popover" role="dialog" aria-label="System status">
                <div className="popover-header">
                  <span>System Status</span>
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs btn-with-icon"
                    onClick={refreshHealth}
                    disabled={healthLoading}
                  >
                    <IconRefresh className={healthLoading ? "spin" : ""} width={12} height={12} />
                    <span>Refresh</span>
                  </button>
                </div>
                <div className="popover-row">
                  <span>Backend API</span>
                  <StatusBadge status={health?.status || "pending"} />
                </div>
                <div className="popover-row">
                  <span>Supabase DB</span>
                  <StatusBadge status={health?.database || "pending"} />
                </div>
                <div className="popover-row">
                  <span>Local LLM (Ollama)</span>
                  <StatusBadge status={health?.ollama || "pending"} />
                </div>
                {health?.ollama_model && (
                  <div className="popover-row">
                    <span>Model</span>
                    <code className="mono tiny">{health.ollama_model}</code>
                  </div>
                )}
                <div className="popover-divider" />
                <div className="popover-row">
                  <span className="muted tiny break-any">{user.email}</span>
                  <button type="button" className="btn btn-ghost btn-xs" onClick={handleLogout}>
                    Sign out
                  </button>
                </div>
              </div>
            )}
          </div>

          <button
            className="btn-icon"
            type="button"
            onClick={() => setTheme((prev) => (prev === "dark" ? "light" : "dark"))}
            aria-label={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
            title={`Switch to ${theme === "dark" ? "light" : "dark"} mode`}
          >
            {theme === "dark" ? <IconSun /> : <IconMoon />}
          </button>
        </div>
      </header>

      {errorBanner && (
        <div className="alert-banner" role="alert">
          <span className="alert-text">{errorBanner}</span>
          <button
            className="btn-close"
            onClick={() => setErrorBanner("")}
            type="button"
            aria-label="Dismiss error"
          >
            <IconX width={16} height={16} />
          </button>
        </div>
      )}

      <main className="layout">
        {drawerOpen && (
          <div className="drawer-backdrop" onClick={() => setDrawerOpen(false)} aria-hidden="true" />
        )}

        <aside className={`sidebar ${drawerOpen ? "open" : ""}`} aria-label="Task history">
          <div className="sidebar-top">
            <button
              type="button"
              className="btn btn-primary btn-sm btn-with-icon new-task-btn"
              onClick={handleNewTask}
            >
              <IconPlus width={14} height={14} />
              <span>New Task</span>
            </button>
            <button
              type="button"
              className="btn-icon mobile-only"
              onClick={() => setDrawerOpen(false)}
              aria-label="Close sidebar"
            >
              <IconX />
            </button>
          </div>

          <div className="sidebar-section-row">
            <span className="section-label">History</span>
            <button
              className="btn-icon-plain"
              onClick={refreshTasks}
              type="button"
              disabled={tasksLoading}
              aria-label="Reload history"
              title="Reload history"
            >
              <IconRefresh className={tasksLoading ? "spin" : ""} width={13} height={13} />
            </button>
          </div>

          {tasks.length >= 4 && (
            <div className="sidebar-search">
              <IconSearch className="search-icon" width={14} height={14} />
              <input
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="Search history..."
                aria-label="Search past tasks"
              />
            </div>
          )}

          {tasks.length > 0 && (
            <div className="filter-pills" role="tablist" aria-label="Filter history">
              {FILTER_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  role="tab"
                  aria-selected={statusFilter === opt.id}
                  className={`filter-pill ${statusFilter === opt.id ? "active" : ""}`}
                  onClick={() => setStatusFilter(opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          )}

          <div className="sidebar-scroll">
            {filteredTasks.length === 0 ? (
              <div className="empty-state-sm">
                <p className="muted">
                  {tasks.length === 0 ? "Your completed tasks appear here." : "No matching tasks."}
                </p>
              </div>
            ) : (
              <ul className="task-list">
                {filteredTasks.map((t) => {
                  const active = selectedTask?.task_id === t.task_id;
                  return (
                    <li key={t.task_id}>
                      <button
                        type="button"
                        className={`task-item ${active ? "active" : ""}`}
                        onClick={() => handleSelectTask(t.task_id)}
                      >
                        <p className="task-item-prompt">{t.prompt}</p>
                        <div className="task-item-meta">
                          <span className={`mini-status mini-${t.status}`}>
                            <span className="status-dot" />
                            <span>{STATUS_LABELS[t.status] || t.status}</span>
                          </span>
                          <span className="task-time">{formatTime(t.created_at)}</span>
                        </div>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </aside>

        <section className="workspace">
          <div className="workspace-inner">
            {!selectedTask && !submitting && (
              <div className="welcome-intro">
                <h1>What can I help you with?</h1>
                <p className="muted">
                  Query candidates and jobs, check hiring policies, or draft emails with human approval.
                </p>
              </div>
            )}

            <form className={`card composer ${selectedTask ? "compact" : ""}`} onSubmit={handleSubmit}>
              <div className="textarea-wrap">
                <textarea
                  ref={textareaRef}
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  onKeyDown={handleComposerKeyDown}
                  placeholder="Ask AgentFlow to look up candidates, check policy, or draft an email..."
                  rows={selectedTask ? 2 : 3}
                  maxLength={2000}
                  disabled={submitting}
                />
                {prompt && !submitting && (
                  <button
                    type="button"
                    className="textarea-clear"
                    onClick={() => {
                      setPrompt("");
                      textareaRef.current?.focus();
                    }}
                    aria-label="Clear prompt"
                  >
                    <IconX width={14} height={14} />
                  </button>
                )}
              </div>

              <div className="composer-actions">
                <span className="muted tiny">
                  {prompt.length > 1600
                    ? `${prompt.length} / 2000 characters`
                    : "Email drafts always wait for your approval."}
                </span>
                <button className="btn btn-primary btn-with-icon" type="submit" disabled={submitting}>
                  {submitting ? (
                    <>
                      <span className="btn-spinner" />
                      <span>Working...</span>
                    </>
                  ) : (
                    <>
                      <IconSend width={14} height={14} />
                      <span>Run</span>
                    </>
                  )}
                </button>
              </div>
            </form>

            {submitting && (
              <div className="card running-card" role="status" aria-live="polite">
                <div className="spinner" />
                <div className="running-copy">
                  <strong>Working on your request...</strong>
                  <p className="muted tiny">Local model responses usually take 5–25 seconds.</p>
                </div>
              </div>
            )}

            {!selectedTask && !submitting && (
              <div className="feature-grid">
                {STARTERS.map((s) => {
                  const Icon = s.icon;
                  return (
                    <button
                      key={s.label}
                      type="button"
                      className="feature-card"
                      onClick={() => applyStarter(s.prompt)}
                    >
                      <span className="feature-icon">
                        <Icon width={17} height={17} />
                      </span>
                      <strong>{s.label}</strong>
                      <span className="muted tiny">{s.desc}</span>
                    </button>
                  );
                })}
              </div>
            )}

            {selectedTask && !submitting && (
              <div className="thread animate-in" key={selectedTask.task_id}>
                <div className="user-turn">
                  <div className="user-bubble">{selectedTask.prompt}</div>
                </div>

                <div className="assistant-turn">
                  <div className="assistant-avatar" aria-hidden="true">
                    <IconSparkles width={15} height={15} />
                  </div>
                  <div className="assistant-content">
                    <div className="assistant-head">
                      <span className="assistant-name">AgentFlow</span>
                      <StatusBadge
                        status={selectedTask.status}
                        pulse={selectedTask.status === "awaiting_approval"}
                      />
                    </div>

                    {selectedTask.status === "awaiting_approval" && selectedTask.pending_draft && (
                      <div className="card approval-card">
                        <div className="approval-header">
                          <div>
                            <h3>Review Email Draft</h3>
                            <p className="muted tiny">
                              Approve to finalize this draft or reject to discard it. No email is ever sent.
                            </p>
                          </div>
                          <StatusBadge status="pending_approval" pulse />
                        </div>

                        <DraftPreview draft={selectedTask.pending_draft} onCopied={showToast} />

                        <input
                          type="text"
                          className="note-input"
                          placeholder="Optional note (e.g. Approved or needs tone edit)"
                          value={reviewNote}
                          onChange={(e) => setReviewNote(e.target.value)}
                          maxLength={500}
                          disabled={deciding}
                        />

                        <div className="approval-actions">
                          <button
                            type="button"
                            className="btn btn-danger btn-with-icon"
                            onClick={() => handleDecision("reject")}
                            disabled={deciding}
                          >
                            <IconX width={14} height={14} />
                            <span>{deciding ? "Saving..." : "Reject & Discard"}</span>
                          </button>
                          <button
                            type="button"
                            className="btn btn-success btn-with-icon"
                            onClick={() => handleDecision("approve")}
                            disabled={deciding}
                          >
                            <IconCheck width={14} height={14} />
                            <span>{deciding ? "Saving..." : "Approve Draft"}</span>
                          </button>
                        </div>
                      </div>
                    )}

                    {selectedTask.error && (
                      <div className="card error-card">
                        <h3>Could not complete task</h3>
                        <p className="break-any">{selectedTask.error}</p>
                      </div>
                    )}

                    {selectedTask.result && (
                      <div className="assistant-message">
                        <FormattedResult text={selectedTask.result} />
                        <div className="message-actions">
                          <CopyButton value={selectedTask.result} label="Copy" onCopied={showToast} />
                          <button
                            type="button"
                            className="btn-action-subtle"
                            onClick={() => setDetailsOpen((prev) => !prev)}
                          >
                            <IconChevron
                              width={13}
                              height={13}
                              className={`chevron ${detailsOpen ? "rotated" : ""}`}
                            />
                            <span>
                              {detailsOpen ? "Hide details" : `${stepCount} steps • ${toolCount} tool${toolCount === 1 ? "" : "s"}`}
                            </span>
                          </button>
                        </div>
                      </div>
                    )}

                    {selectedTask.status === "completed" && selectedTask.pending_draft && (
                      <div className="card draft-final-card">
                        <div className="panel-header">
                          <h3>Saved Draft (Not Sent)</h3>
                          <StatusBadge status={selectedTask.pending_draft.status} />
                        </div>
                        <DraftPreview draft={selectedTask.pending_draft} onCopied={showToast} />
                      </div>
                    )}

                    {!selectedTask.result && (
                      <div className="message-actions">
                        <button
                          type="button"
                          className="btn-action-subtle"
                          onClick={() => setDetailsOpen((prev) => !prev)}
                        >
                          <IconChevron
                            width={13}
                            height={13}
                            className={`chevron ${detailsOpen ? "rotated" : ""}`}
                          />
                          <span>
                            {detailsOpen ? "Hide details" : `${stepCount} steps • ${toolCount} tool${toolCount === 1 ? "" : "s"}`}
                          </span>
                        </button>
                      </div>
                    )}

                    {detailsOpen && (
                      <div className="card details-panel">
                        <PipelineStepper steps={selectedTask.steps} status={selectedTask.status} />

                        <div className="details-meta-row">
                          <code className="mono tiny muted break-any">{selectedTask.task_id}</code>
                          <CopyButton value={selectedTask.task_id} label="Copy ID" onCopied={showToast} />
                        </div>

                        <div className="view-tabs" role="tablist" aria-label="Details tab">
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailsTab === "trace"}
                            className={`tab-btn ${detailsTab === "trace" ? "active" : ""}`}
                            onClick={() => setDetailsTab("trace")}
                          >
                            Steps ({stepCount})
                          </button>
                          <button
                            type="button"
                            role="tab"
                            aria-selected={detailsTab === "tools"}
                            className={`tab-btn ${detailsTab === "tools" ? "active" : ""}`}
                            onClick={() => setDetailsTab("tools")}
                          >
                            Tool Calls ({toolCount})
                          </button>
                        </div>

                        {detailsTab === "trace" && (
                          <div className="details-pane">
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
                            {selectedTask.steps?.length ? (
                              <ol className="step-list">
                                {selectedTask.steps.map((s) => (
                                  <li key={s.step}>
                                    <div className="step-top-row">
                                      <span className={`node-tag node-${s.node}`}>{s.node}</span>
                                      <span className="step-time">{formatTime(s.timestamp)}</span>
                                    </div>
                                    <span className="step-msg">{s.message}</span>
                                  </li>
                                ))}
                              </ol>
                            ) : (
                              <p className="muted tiny">No execution steps logged.</p>
                            )}
                          </div>
                        )}

                        {detailsTab === "tools" && (
                          <div className="details-pane">
                            {selectedTask.tool_calls?.length ? (
                              <div className="tool-list">
                                {selectedTask.tool_calls.map((tc) => {
                                  const isOpen = Boolean(expandedTools[tc.call_id]);
                                  const argsText = formatJsonPreview(tc.arguments);
                                  const previewText = formatJsonPreview(tc.result_preview);
                                  return (
                                    <div key={tc.call_id} className="tool-item">
                                      <button
                                        type="button"
                                        className="tool-summary"
                                        onClick={() =>
                                          setExpandedTools((prev) => ({
                                            ...prev,
                                            [tc.call_id]: !prev[tc.call_id],
                                          }))
                                        }
                                        aria-expanded={isOpen}
                                      >
                                        <span className="tool-summary-left">
                                          <IconChevron
                                            className={`chevron ${isOpen ? "rotated" : ""}`}
                                            width={14}
                                            height={14}
                                          />
                                          <span className="tool-name mono">{tc.tool_name}</span>
                                        </span>
                                        <span className="tool-meta">
                                          <StatusBadge status={tc.status} />
                                          <span className="muted tiny">{tc.duration_ms}ms</span>
                                        </span>
                                      </button>
                                      {isOpen && (
                                        <div className="tool-body">
                                          <div className="code-header">
                                            <span className="section-label">Arguments</span>
                                            <CopyButton value={argsText} label="Copy" onCopied={showToast} />
                                          </div>
                                          <pre className="code-block">{argsText}</pre>
                                          <div className="code-header">
                                            <span className="section-label">Result Preview</span>
                                            <CopyButton value={previewText} label="Copy" onCopied={showToast} />
                                          </div>
                                          <pre className="code-block">{previewText}</pre>
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            ) : (
                              <p className="muted tiny">No tools were called for this task.</p>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
        </section>
      </main>

      {toast && (
        <div className="toast" role="status" aria-live="polite">
          <IconCheck width={14} height={14} />
          <span>{toast}</span>
        </div>
      )}
    </div>
  );
}
