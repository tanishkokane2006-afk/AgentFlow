import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api.js";
import { computePollDelayMs, useTaskPolling } from "../hooks/useTaskPolling.js";

vi.mock("../api.js", async () => {
  const actual = await vi.importActual("../api.js");
  return { ...actual, getTask: vi.fn() };
});

describe("useTaskPolling", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    api.getTask.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("computes adaptive backoff and exponential error backoff", () => {
    expect(computePollDelayMs(0, 0)).toBe(1500);
    expect(computePollDelayMs(10, 0)).toBe(3000);
    expect(computePollDelayMs(20, 0)).toBe(5000);
    expect(computePollDelayMs(0, 1)).toBe(3000);
    expect(computePollDelayMs(0, 2)).toBe(6000);
    expect(computePollDelayMs(0, 5)).toBe(15000);
  });

  it("polls active task with noCache once after mutation and stops on completed", async () => {
    const forceNoCacheRef = { current: true };
    const onTaskUpdate = vi.fn();
    const onStatusChange = vi.fn();

    api.getTask.mockResolvedValueOnce({
      task_id: "t1",
      status: "completed",
      task_version: 3,
      updated_at: "2026-12-30T12:00:05Z",
    });

    const { rerender } = renderHook(
      ({ task }) =>
        useTaskPolling({
          task,
          enabled: true,
          forceNoCacheRef,
          onTaskUpdate,
          onStatusChange,
        }),
      {
        initialProps: {
          task: {
            task_id: "t1",
            status: "queued",
            task_version: 1,
            updated_at: "2026-12-30T12:00:00Z",
          },
        },
      }
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });

    expect(api.getTask).toHaveBeenCalledTimes(1);
    expect(api.getTask.mock.calls[0][1].noCache).toBe(true);
    expect(forceNoCacheRef.current).toBe(false);
    expect(onTaskUpdate).toHaveBeenCalledWith(expect.objectContaining({ status: "completed" }));
    expect(onStatusChange).toHaveBeenCalledTimes(1);

    rerender({
      task: {
        task_id: "t1",
        status: "completed",
        task_version: 3,
        updated_at: "2026-12-30T12:00:05Z",
      },
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10000);
    });
    expect(api.getTask).toHaveBeenCalledTimes(1);
  });

  it("ignores stale responses with lower task_version", async () => {
    const onTaskUpdate = vi.fn();
    api.getTask.mockResolvedValueOnce({
      task_id: "t1",
      status: "queued",
      task_version: 2,
      updated_at: "2026-12-30T12:00:02Z",
    });

    renderHook(() =>
      useTaskPolling({
        task: {
          task_id: "t1",
          status: "running",
          task_version: 5,
          updated_at: "2026-12-30T12:00:05Z",
        },
        enabled: true,
        onTaskUpdate,
      })
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(onTaskUpdate).not.toHaveBeenCalled();
  });

  it("stops on 401 and invokes onAuthError", async () => {
    const onAuthError = vi.fn();
    api.getTask.mockRejectedValueOnce(new api.ApiError("Unauthorized", 401));

    const { result } = renderHook(() =>
      useTaskPolling({
        task: { task_id: "t1", status: "queued", task_version: 1 },
        enabled: true,
        onAuthError,
      })
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });
    expect(onAuthError).toHaveBeenCalledTimes(1);
    expect(result.current.pollingPaused).toBe(true);
  });

  it("pauses polling after 5 consecutive errors", async () => {
    api.getTask.mockRejectedValue(new api.ApiError("Down", 503));

    const { result } = renderHook(() =>
      useTaskPolling({
        task: { task_id: "t1", status: "queued", task_version: 1 },
        enabled: true,
      })
    );

    await act(async () => {
      for (let i = 0; i < 6; i += 1) {
        await vi.advanceTimersByTimeAsync(16000);
      }
    });

    expect(api.getTask).toHaveBeenCalledTimes(5);
    expect(result.current.pollingPaused).toBe(true);
    expect(result.current.consecutiveErrors).toBe(5);
  });

  it("pauses polling while document is hidden and resumes on visible", async () => {
    api.getTask.mockResolvedValue({ task_id: "t1", status: "running", task_version: 2 });

    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "hidden",
    });

    renderHook(() =>
      useTaskPolling({
        task: { task_id: "t1", status: "queued", task_version: 1 },
        enabled: true,
      })
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(6000);
    });
    expect(api.getTask).toHaveBeenCalledTimes(0);

    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "visible",
    });
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await Promise.resolve();
    });
    expect(api.getTask).toHaveBeenCalledTimes(1);
  });
});
