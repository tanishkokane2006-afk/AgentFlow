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
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(path, options = {}) {
  const token = getStoredToken();
  const headers = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(options.headers || {}),
  };

  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
  });

  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }

  if (!res.ok) {
    const message =
      (data && (data.detail || (Array.isArray(data.errors) && data.errors.join("; ")))) ||
      `Request failed (${res.status})`;
    throw new ApiError(message, res.status);
  }
  return data;
}

export function getHealth() {
  return request("/health");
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

export function getMe() {
  return request("/auth/me");
}

export function listTasks(limit = 30) {
  return request(`/tasks?limit=${limit}`);
}

export function getTask(taskId) {
  return request(`/tasks/${encodeURIComponent(taskId)}`);
}

export function createTask(prompt, sessionId) {
  return request("/tasks", {
    method: "POST",
    body: JSON.stringify({ prompt, session_id: sessionId || null }),
  });
}

export function approveTask(taskId, note) {
  return request(`/tasks/${encodeURIComponent(taskId)}/approve`, {
    method: "POST",
    body: JSON.stringify({ note: note || null }),
  });
}

export function rejectTask(taskId, note) {
  return request(`/tasks/${encodeURIComponent(taskId)}/reject`, {
    method: "POST",
    body: JSON.stringify({ note: note || null }),
  });
}

export { API_BASE };
