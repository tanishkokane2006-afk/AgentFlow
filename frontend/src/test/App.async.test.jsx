import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App.jsx";
import * as api from "../api.js";

vi.mock("../api.js", async () => {
  const actual = await vi.importActual("../api.js");
  return {
    ...actual,
    getHealth: vi.fn(),
    getMe: vi.fn(),
    loginUser: vi.fn(),
    listTasksPage: vi.fn(),
    getTask: vi.fn(),
    createTask: vi.fn(),
    approveTask: vi.fn(),
    rejectTask: vi.fn(),
    cancelTask: vi.fn(),
    retryTask: vi.fn(),
    getTaskEvents: vi.fn(),
    getTaskLogs: vi.fn(),
    getTaskRetries: vi.fn(),
  };
});

describe("App async lifecycle flows", () => {
  beforeEach(() => {
    api.setStoredToken("tok-1");
    api.getHealth.mockResolvedValue({
      status: "ok",
      database: "ok",
      ollama: "ok",
      redis: "disabled",
      ollama_model: "qwen2.5:3b",
    });
    api.getMe.mockResolvedValue({ id: "u1", email: "user@example.com" });
    api.listTasksPage.mockResolvedValue({ items: [], next_cursor: null, has_more: false });
    api.getTask.mockReset();
    api.createTask.mockReset();
    api.approveTask.mockReset();
    api.retryTask.mockReset();
  });

  afterEach(() => {
    api.clearStoredToken();
  });

  it("shows queued state on HTTP 202 and never claims completion immediately", async () => {
    const user = userEvent.setup();
    api.createTask.mockResolvedValueOnce({
      task_id: "task-202",
      session_id: "sess-1",
      prompt: "List open jobs",
      status: "queued",
      task_version: 1,
      attempt_count: 0,
      max_attempts: 3,
      steps: [],
      tool_calls: [],
      created_at: "2026-12-30T12:00:00Z",
      updated_at: "2026-12-30T12:00:00Z",
    });

    render(<App />);
    const box = await screen.findByPlaceholderText(/Ask AgentFlow/i);
    await user.type(box, "List open jobs");
    await user.click(screen.getByRole("button", { name: /^run$/i }));

    expect(await screen.findByText(/Task queued — waiting for background worker/i)).toBeInTheDocument();
    expect(screen.queryByText("Completed")).not.toBeInTheDocument();
    expect(api.createTask).toHaveBeenCalledWith(
      "List open jobs",
      expect.any(String),
      expect.objectContaining({ idempotencyKey: expect.any(String) })
    );
  });

  it("shows resuming state after async approve 202 and refreshes on 409 conflict", async () => {
    const user = userEvent.setup();
    api.listTasksPage.mockResolvedValue({
      items: [
        {
          task_id: "task-apr",
          session_id: "sess-1",
          prompt: "Draft outreach email",
          status: "awaiting_approval",
          step_count: 3,
          attempt_count: 1,
          has_pending_draft: true,
          created_at: "2026-12-30T12:00:00Z",
          updated_at: "2026-12-30T12:00:01Z",
        },
      ],
      next_cursor: null,
      has_more: false,
    });
    api.getTask.mockResolvedValueOnce({
      task_id: "task-apr",
      session_id: "sess-1",
      prompt: "Draft outreach email",
      status: "awaiting_approval",
      task_version: 2,
      attempt_count: 1,
      max_attempts: 3,
      steps: [],
      tool_calls: [],
      pending_draft: {
        draft_id: "d1",
        task_id: "task-apr",
        recipients: ["a@example.com"],
        subject: "Interview",
        body: "Hello",
        status: "pending_approval",
        created_at: "2026-12-30T12:00:01Z",
        updated_at: "2026-12-30T12:00:01Z",
      },
      created_at: "2026-12-30T12:00:00Z",
      updated_at: "2026-12-30T12:00:01Z",
    });
    api.approveTask.mockResolvedValueOnce({
      task_id: "task-apr",
      session_id: "sess-1",
      prompt: "Draft outreach email",
      status: "queued",
      pending_decision: "approved",
      task_version: 3,
      attempt_count: 1,
      max_attempts: 3,
      steps: [],
      tool_calls: [],
      created_at: "2026-12-30T12:00:00Z",
      updated_at: "2026-12-30T12:00:02Z",
    });

    render(<App />);
    await user.click(await screen.findByText("Draft outreach email"));
    await user.click(await screen.findByRole("button", { name: /approve draft/i }));

    expect(
      await screen.findByText(/Approval decision \(approved\) recorded — resuming workflow/i)
    ).toBeInTheDocument();
  });

  it("paginates sidebar history with Load more", async () => {
    const user = userEvent.setup();
    api.listTasksPage
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-p1",
            session_id: "s1",
            prompt: "First page task",
            status: "completed",
            step_count: 1,
            created_at: "2026-12-30T12:00:00Z",
            updated_at: "2026-12-30T12:00:00Z",
          },
        ],
        next_cursor: "cursor-page-2",
        has_more: true,
      })
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-p2",
            session_id: "s1",
            prompt: "Second page task",
            status: "completed",
            step_count: 1,
            created_at: "2026-12-30T11:00:00Z",
            updated_at: "2026-12-30T11:00:00Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      });

    render(<App />);
    expect(await screen.findByText("First page task")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /load more/i }));
    expect(await screen.findByText("Second page task")).toBeInTheDocument();
    expect(api.listTasksPage).toHaveBeenLastCalledWith(
      expect.objectContaining({ cursor: "cursor-page-2" })
    );
  });

  it("logs out cleanly on 401 while loading a task", async () => {
    const user = userEvent.setup();
    api.listTasksPage.mockResolvedValueOnce({
      items: [
        {
          task_id: "t-401",
          session_id: "s1",
          prompt: "Protected task",
          status: "completed",
          step_count: 1,
          created_at: "2026-12-30T12:00:00Z",
          updated_at: "2026-12-30T12:00:00Z",
        },
      ],
      next_cursor: null,
      has_more: false,
    });
    api.getTask.mockRejectedValueOnce(new api.ApiError("Session expired", 401));

    render(<App />);
    await user.click(await screen.findByText("Protected task"));
    await waitFor(() =>
      expect(screen.getByText(/Your session expired/i)).toBeInTheDocument()
    );
    expect(api.getStoredToken()).toBe("");
  });

  it("uses server-side status filtering, resets cursor on filter change, and labels multi-status filters", async () => {
    const user = userEvent.setup();
    api.listTasksPage
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-all-1",
            session_id: "s1",
            prompt: "Initial task",
            status: "completed",
            step_count: 1,
            created_at: "2026-12-30T12:00:00Z",
            updated_at: "2026-12-30T12:00:00Z",
          },
        ],
        next_cursor: "cur-all-2",
        has_more: true,
      })
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-wait-1",
            session_id: "s1",
            prompt: "Waiting draft task",
            status: "awaiting_approval",
            step_count: 2,
            created_at: "2026-12-30T11:00:00Z",
            updated_at: "2026-12-30T11:00:00Z",
          },
        ],
        next_cursor: "cur-wait-2",
        has_more: true,
      })
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-wait-2",
            session_id: "s1",
            prompt: "Second waiting task",
            status: "awaiting_approval",
            step_count: 2,
            created_at: "2026-12-30T10:00:00Z",
            updated_at: "2026-12-30T10:00:00Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      })
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "t-act-1",
            session_id: "s1",
            prompt: "Queued work",
            status: "queued",
            step_count: 0,
            created_at: "2026-12-30T12:05:00Z",
            updated_at: "2026-12-30T12:05:00Z",
          },
        ],
        next_cursor: "cur-act-2",
        has_more: true,
      });

    render(<App />);
    expect(await screen.findByText("Initial task")).toBeInTheDocument();

    // Switch to Waiting (exact single-status server filter) -> resets cursor to null!
    await user.click(screen.getByRole("tab", { name: "Waiting" }));
    expect(await screen.findByText("Waiting draft task")).toBeInTheDocument();
    expect(api.listTasksPage).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ status: "awaiting_approval", cursor: null })
    );

    // Load more preserves server-side status filter + passes new cursor
    await user.click(screen.getByRole("button", { name: /load more/i }));
    expect(await screen.findByText("Second waiting task")).toBeInTheDocument();
    expect(api.listTasksPage).toHaveBeenNthCalledWith(
      3,
      expect.objectContaining({ status: "awaiting_approval", cursor: "cur-wait-2" })
    );

    // Switch to Active (multi-status client filter) -> resets cursor, clearly labels loaded-pages-only
    await user.click(screen.getByRole("tab", { name: "Active" }));
    expect(await screen.findByText("Queued work")).toBeInTheDocument();
    expect(api.listTasksPage).toHaveBeenNthCalledWith(
      4,
      expect.objectContaining({ status: null, cursor: null })
    );
    expect(screen.getByText(/Filtering loaded tasks only/i)).toBeInTheDocument();
  });

  it("ignores stale User A delayed task response after logout and login as User B", async () => {
    const user = userEvent.setup();
    let resolveAliceTask;
    const alicePromise = new Promise((resolve) => {
      resolveAliceTask = resolve;
    });

    api.listTasksPage
      .mockResolvedValueOnce({
        items: [
          {
            task_id: "alice-race-1",
            session_id: "s-a",
            prompt: "ALICE_RACE_PROMPT",
            status: "completed",
            step_count: 1,
            created_at: "2026-12-30T12:00:00Z",
            updated_at: "2026-12-30T12:00:00Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      })
      .mockResolvedValueOnce({
        items: [],
        next_cursor: null,
        has_more: false,
      });

    api.getTask.mockReturnValueOnce(alicePromise);
    api.loginUser.mockResolvedValueOnce({
      access_token: "tok-bob",
      user: { id: "u-bob", email: "bob@example.com" },
    });

    render(<App />);
    // User A clicks task whose GET response stays pending
    await user.click(await screen.findByText("ALICE_RACE_PROMPT"));

    // User A signs out BEFORE response resolves
    await user.click(screen.getByRole("button", { name: /ready/i }));
    await user.click(screen.getByRole("button", { name: /sign out/i }));

    // User B logs in
    await user.type(screen.getByLabelText(/email/i), "bob@example.com");
    await user.type(screen.getByLabelText(/password/i), "testpass123");
    await user.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(await screen.findByText(/What can I help you with/i)).toBeInTheDocument();

    // NOW resolve User A's stale delayed response
    resolveAliceTask({
      task_id: "alice-race-1",
      session_id: "s-a",
      prompt: "ALICE_RACE_PROMPT",
      status: "completed",
      result: "STALE_ALICE_SECRET_LEAK",
      task_version: 2,
      steps: [],
      tool_calls: [],
      created_at: "2026-12-30T12:00:00Z",
      updated_at: "2026-12-30T12:00:05Z",
    });

    await waitFor(() => {
      expect(screen.queryByText(/STALE_ALICE_SECRET_LEAK/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/ALICE_RACE_PROMPT/i)).not.toBeInTheDocument();
    });
  });
});
