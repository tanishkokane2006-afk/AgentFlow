const API_BASE = (import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");

async function request(path, options = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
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
    throw new Error(message);
  }
  return data;
}

export function getHealth() {
  return request("/health");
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
