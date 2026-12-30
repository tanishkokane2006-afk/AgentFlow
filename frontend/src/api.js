const API_BASE = (import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");
const TOKEN_KEY = "agentflow-token";

export function getStoredToken() {
  try {
    return localStorage.getItem(TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function setStoredToken(token) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    // ignore storage errors
  }
}

export function clearStoredToken() {
  setStoredToken("");
}

export class ApiError extends Error {
  constructor(message, status, { detail = null, errors = null, requestId = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail ?? message;
    this.errors = Array.isArray(errors) ? errors : [];
    this.requestId = requestId;
  }

  get isAuthError() {
    return this.status === 401;
  }

  get isNotFound() {
    return this.status === 404;
  }

  get isConflict() {
    return this.status === 409;
  }

  get isValidation() {
    return this.status === 422;
  }

  get isServiceUnavailable() {
    return this.status === 503;
  }
}

function buildQuery(params = {}) {
  const qs = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && String(v) !== "") {
      qs.set(k, String(v));
    }
  });
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : "";
}

async function request(path, options = {}) {
  const {
    idempotencyKey = null,
    noCache = false,
    onReplay = null,
    headers: extraHeaders = {},
    tokenOverride = undefined,
    ...fetchOptions
  } = options;

  const token = tokenOverride !== undefined ? tokenOverride : getStoredToken();
  const headers = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
    ...(noCache ? { "Cache-Control": "no-cache" } : {}),
    ...extraHeaders,
  };

  let res;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...fetchOptions,
      headers,
    });
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    throw new ApiError("Network unavailable. Check that the API server is reachable.", 0);
  }

  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }

  const requestId = res.headers?.get?.("X-Request-ID") || null;

  if (!res.ok) {
    const errors = Array.isArray(data?.errors) ? data.errors : [];
    const detail = data?.detail || null;
    const message =
      (errors.length > 0 && detail ? `${detail} (${errors.join("; ")})` : null) ||
      detail ||
      (errors.length > 0 ? errors.join("; ") : null) ||
      `Request failed (${res.status})`;
    throw new ApiError(message, res.status, { detail, errors, requestId });
  }

  // Note: X-Idempotent-Replay is only readable cross-origin if CORS expose_headers includes it.
  if (typeof onReplay === "function" && res.headers?.get?.("X-Idempotent-Replay") === "true") {
    onReplay(true);
  }

  return data;
}

export function getHealth(options = {}) {
  return request("/health", options);
}

export function loginUser(email, password) {
  return request("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export function signupUser(email, password) {
  return request("/auth/signup", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export function getMe(options = {}) {
  return request("/auth/me", options);
}

export function listTasks(limit = 30, options = {}) {
  return request(`/tasks${buildQuery({ limit })}`, options);
}

export function listTasksPage({ limit = 30, status = null, cursor = null, signal } = {}) {
  return request(`/tasks/page${buildQuery({ limit, status, cursor })}`, { signal });
}

export function getTask(taskId, { noCache = false, signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}`, { noCache, signal });
}

export function createTask(prompt, sessionId, options = {}) {
  const { idempotencyKey = null, signal, onReplay } = options;
  return request("/tasks", {
    method: "POST",
    body: JSON.stringify({
      prompt,
      session_id: sessionId || null,
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
    idempotencyKey,
    signal,
    onReplay,
  });
}

export function cancelTask(taskId, { signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}/cancel`, {
    method: "POST",
    signal,
  });
}

export function retryTask(taskId, { signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}/retry`, {
    method: "POST",
    signal,
  });
}

export function approveTask(taskId, note, options = {}) {
  const { idempotencyKey = null, signal, onReplay } = options;
  return request(`/tasks/${encodeURIComponent(taskId)}/approve`, {
    method: "POST",
    body: JSON.stringify({
      note: note || null,
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
    idempotencyKey,
    signal,
    onReplay,
  });
}

export function rejectTask(taskId, note, options = {}) {
  const { idempotencyKey = null, signal, onReplay } = options;
  return request(`/tasks/${encodeURIComponent(taskId)}/reject`, {
    method: "POST",
    body: JSON.stringify({
      note: note || null,
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
    idempotencyKey,
    signal,
    onReplay,
  });
}

export function getTaskEvents(taskId, { limit = 50, cursor = null, signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}/events${buildQuery({ limit, cursor })}`, {
    signal,
  });
}

export function getTaskLogs(taskId, { limit = 50, cursor = null, signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}/logs${buildQuery({ limit, cursor })}`, {
    signal,
  });
}

export function getTaskRetries(taskId, { limit = 50, cursor = null, signal } = {}) {
  return request(`/tasks/${encodeURIComponent(taskId)}/retries${buildQuery({ limit, cursor })}`, {
    signal,
  });
}

export { API_BASE };
