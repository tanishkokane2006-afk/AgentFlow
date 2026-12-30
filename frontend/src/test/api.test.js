import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  approveTask,
  cancelTask,
  clearStoredToken,
  createTask,
  getTask,
  getTaskEvents,
  getTaskLogs,
  getTaskRetries,
  listTasksPage,
  retryTask,
  setStoredToken,
} from "../api.js";

function mockResponse(body, { status = 200, headers = {} } = {}) {
  const hdrs = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => hdrs.get(name.toLowerCase()) || null },
    json: async () => body,
  };
}

describe("api client async contracts", () => {
  beforeEach(() => {
    setStoredToken("jwt-test");
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    clearStoredToken();
    vi.unstubAllGlobals();
  });

  it("sends Idempotency-Key and detects X-Idempotent-Replay on 202 createTask", async () => {
    const onReplay = vi.fn();
    fetch.mockResolvedValueOnce(
      mockResponse(
        { task_id: "t1", status: "queued" },
        { status: 202, headers: { "X-Idempotent-Replay": "true" } }
      )
    );

    const res = await createTask("hello world", "sess_1", {
      idempotencyKey: "idem-abc",
      onReplay,
    });

    expect(res.status).toBe("queued");
    expect(onReplay).toHaveBeenCalledWith(true);
    const [url, init] = fetch.mock.calls[0];
    expect(url).toMatch(/\/tasks$/);
    expect(init.method).toBe("POST");
    expect(init.headers["Idempotency-Key"]).toBe("idem-abc");
    expect(init.headers.Authorization).toBe("Bearer jwt-test");
    expect(JSON.parse(init.body)).toEqual({
      prompt: "hello world",
      session_id: "sess_1",
      idempotency_key: "idem-abc",
    });
  });

  it("sends Cache-Control: no-cache on getTask when requested", async () => {
    fetch.mockResolvedValueOnce(mockResponse({ task_id: "t1", status: "running" }));
    await getTask("t1", { noCache: true });
    expect(fetch.mock.calls[0][1].headers["Cache-Control"]).toBe("no-cache");
  });

  it("calls listTasksPage and audit endpoints with cursor params", async () => {
    fetch.mockResolvedValue(mockResponse({ items: [], next_cursor: null, has_more: false }));

    await listTasksPage({ limit: 20, status: "awaiting_approval", cursor: "cur1" });
    await getTaskEvents("t/1", { limit: 15, cursor: "e1" });
    await getTaskLogs("t/1", { limit: 15 });
    await getTaskRetries("t/1", { limit: 10, cursor: "r1" });
    await cancelTask("t/1");
    await retryTask("t/1");
    await approveTask("t/1", "ok", { idempotencyKey: "apr-1" });

    expect(fetch.mock.calls[0][0]).toContain("/tasks/page?limit=20&status=awaiting_approval&cursor=cur1");
    expect(fetch.mock.calls[1][0]).toContain("/tasks/t%2F1/events?limit=15&cursor=e1");
    expect(fetch.mock.calls[2][0]).toContain("/tasks/t%2F1/logs?limit=15");
    expect(fetch.mock.calls[3][0]).toContain("/tasks/t%2F1/retries?limit=10&cursor=r1");
    expect(fetch.mock.calls[4][0]).toContain("/tasks/t%2F1/cancel");
    expect(fetch.mock.calls[5][0]).toContain("/tasks/t%2F1/retry");
    expect(fetch.mock.calls[6][1].headers["Idempotency-Key"]).toBe("apr-1");
  });

  it("maps HTTP errors to typed ApiError flags", async () => {
    const cases = [
      [401, { detail: "Unauthorized" }, "isAuthError"],
      [404, { detail: "Not found" }, "isNotFound"],
      [409, { detail: "Conflict" }, "isConflict"],
      [422, { detail: "Invalid", errors: ["prompt: too short"] }, "isValidation"],
      [503, { detail: "DB down" }, "isServiceUnavailable"],
    ];

    for (const [status, body, flag] of cases) {
      fetch.mockResolvedValueOnce(
        mockResponse(body, { status, headers: { "X-Request-ID": "req-9" } })
      );
      let caught = null;
      try {
        await getTask("t1");
      } catch (err) {
        caught = err;
      }
      expect(caught).toBeInstanceOf(ApiError);
      expect(caught.status).toBe(status);
      expect(caught[flag]).toBe(true);
      expect(caught.requestId).toBe("req-9");
    }
  });
});
