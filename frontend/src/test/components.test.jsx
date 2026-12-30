import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api.js";
import { StatusBadge } from "../components/StatusBadge.jsx";
import { SystemStatusPopover } from "../components/SystemStatusPopover.jsx";
import { TaskActionBar } from "../components/TaskActionBar.jsx";
import { TaskAuditPanel } from "../components/TaskAuditPanel.jsx";

vi.mock("../api.js", async () => {
  const actual = await vi.importActual("../api.js");
  return {
    ...actual,
    getTaskEvents: vi.fn(),
    getTaskLogs: vi.fn(),
    getTaskRetries: vi.fn(),
  };
});

describe("Phase 9 components", () => {
  beforeEach(() => {
    api.getTaskEvents.mockReset();
    api.getTaskLogs.mockReset();
    api.getTaskRetries.mockReset();
  });

  it("renders async status labels in StatusBadge", () => {
    const { rerender } = render(<StatusBadge status="queued" />);
    expect(screen.getByText("Queued")).toBeInTheDocument();
    rerender(<StatusBadge status="retrying" />);
    expect(screen.getByText("Retrying")).toBeInTheDocument();
    rerender(<StatusBadge status="cancelled" />);
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
  });

  it("TaskActionBar shows Cancel for queued, Retry for failed, and Start new task for blocked approval retry", () => {
    const { rerender } = render(
      <TaskActionBar task={{ task_id: "t1", status: "queued" }} />
    );
    expect(screen.getByRole("button", { name: /cancel/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry task/i })).not.toBeInTheDocument();

    rerender(<TaskActionBar task={{ task_id: "t1", status: "failed" }} />);
    expect(screen.getByRole("button", { name: /retry task/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /cancel/i })).not.toBeInTheDocument();

    rerender(
      <TaskActionBar
        task={{ task_id: "t1", status: "cancelled", pending_decision: "approved" }}
      />
    );
    expect(screen.queryByRole("button", { name: /retry task/i })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /start new task/i })).toBeInTheDocument();
  });

  it("TaskAuditPanel lazy-loads events and supports cursor pagination", async () => {
    const user = userEvent.setup();
    api.getTaskEvents
      .mockResolvedValueOnce({
        items: [
          {
            event_id: "e1",
            task_id: "t1",
            event_type: "task.created",
            from_status: null,
            to_status: "queued",
            actor: "api",
            created_at: "2026-12-30T12:00:00Z",
          },
        ],
        next_cursor: "cur-2",
        has_more: true,
      })
      .mockResolvedValueOnce({
        items: [
          {
            event_id: "e2",
            task_id: "t1",
            event_type: "task.completed",
            from_status: "running",
            to_status: "completed",
            actor: "worker",
            created_at: "2026-12-30T12:00:05Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      });

    render(<TaskAuditPanel taskId="t1" taskStatus="completed" activeTab="events" />);

    expect(await screen.findByText("task.created")).toBeInTheDocument();
    expect(api.getTaskLogs).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: /load more/i }));
    expect(await screen.findByText("task.completed")).toBeInTheDocument();
    expect(api.getTaskEvents).toHaveBeenLastCalledWith(
      "t1",
      expect.objectContaining({ cursor: "cur-2" })
    );
    expect(screen.queryByRole("button", { name: /load more/i })).not.toBeInTheDocument();
  });

  it("TaskAuditPanel resets cursor and reloads page 1 on 422", async () => {
    const user = userEvent.setup();
    api.getTaskLogs
      .mockResolvedValueOnce({
        items: [
          {
            log_id: 1,
            level: "info",
            component: "worker",
            message: "First log",
            created_at: "2026-12-30T12:00:00Z",
          },
        ],
        next_cursor: "bad-cur",
        has_more: true,
      })
      .mockRejectedValueOnce(new api.ApiError("Invalid cursor", 422))
      .mockResolvedValueOnce({
        items: [
          {
            log_id: 2,
            level: "info",
            component: "worker",
            message: "Reloaded log",
            created_at: "2026-12-30T12:00:01Z",
          },
        ],
        next_cursor: null,
        has_more: false,
      });

    render(<TaskAuditPanel taskId="t1" taskStatus="running" activeTab="logs" />);
    expect(await screen.findByText("First log")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /load more/i }));
    await waitFor(() => expect(screen.getByText("Reloaded log")).toBeInTheDocument());
  });

  it("SystemStatusPopover shows Redis as advisory without breaking status", () => {
    render(
      <SystemStatusPopover
        health={{
          status: "ok",
          database: "ok",
          ollama: "ok",
          redis: "error",
          ollama_model: "qwen2.5:3b",
        }}
        healthLoading={false}
        userEmail="u@example.com"
        onRefresh={() => {}}
        onLogout={() => {}}
      />
    );
    expect(screen.getByText("Redis Cache (Advisory)")).toBeInTheDocument();
    expect(screen.getByText("Degraded")).toBeInTheDocument();
    expect(screen.getByText("qwen2.5:3b")).toBeInTheDocument();
  });
});
