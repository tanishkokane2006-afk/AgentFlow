import { useCallback, useEffect, useRef, useState } from "react";
import { getTask } from "../api.js";
import { isActiveStatus, isNewerOrEqualTask } from "../taskConstants.js";

const BASE_POLL_MS = 1500;
const MID_POLL_MS = 3000;
const SLOW_POLL_MS = 5000;
const MAX_ERROR_BACKOFF_MS = 15000;
const MAX_CONSECUTIVE_ERRORS = 5;

export function computePollDelayMs(pollCount, consecutiveErrors = 0) {
  if (consecutiveErrors > 0) {
    return Math.min(BASE_POLL_MS * Math.pow(2, consecutiveErrors), MAX_ERROR_BACKOFF_MS);
  }
  if (pollCount < 10) return BASE_POLL_MS;
  if (pollCount < 20) return MID_POLL_MS;
  return SLOW_POLL_MS;
}

/**
 * Polls an active task with adaptive backoff, visibility pausing, AbortController cancellation,
 * request sequencing, and monotonic task_version protection.
 */
export function useTaskPolling({
  task,
  enabled = true,
  forceNoCacheRef = null,
  onTaskUpdate,
  onStatusChange,
  onAuthError,
  onNotFound,
}) {
  const [isPolling, setIsPolling] = useState(false);
  const [pollingPaused, setPollingPaused] = useState(false);
  const [pollError, setPollError] = useState("");
  const [consecutiveErrors, setConsecutiveErrors] = useState(0);

  const taskId = task?.task_id || null;
  const taskStatus = task?.status || null;
  const active = Boolean(enabled && taskId && isActiveStatus(taskStatus));

  const latestTaskRef = useRef(task);
  latestTaskRef.current = task;

  const callbacksRef = useRef({ onTaskUpdate, onStatusChange, onAuthError, onNotFound });
  callbacksRef.current = { onTaskUpdate, onStatusChange, onAuthError, onNotFound };

  const timerRef = useRef(null);
  const abortRef = useRef(null);
  const reqSeqRef = useRef(0);
  const pollCountRef = useRef(0);
  const errCountRef = useRef(0);
  const mountedRef = useRef(true);
  const activeTaskIdRef = useRef(taskId);

  const clearTimer = useCallback(() => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const cancelInFlight = useCallback(() => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearTimer();
      cancelInFlight();
    };
  }, [clearTimer, cancelInFlight]);

  // Reset error/backoff counters when switching tasks.
  useEffect(() => {
    if (activeTaskIdRef.current !== taskId) {
      activeTaskIdRef.current = taskId;
      clearTimer();
      cancelInFlight();
      reqSeqRef.current += 1;
      pollCountRef.current = 0;
      errCountRef.current = 0;
      setConsecutiveErrors(0);
      setPollError("");
      setPollingPaused(false);
    }
  }, [taskId, clearTimer, cancelInFlight]);

  const executePoll = useCallback(
    async (targetTaskId, { noCache = false } = {}) => {
      if (!targetTaskId || !mountedRef.current) return null;

      cancelInFlight();
      const controller = new AbortController();
      abortRef.current = controller;
      const mySeq = ++reqSeqRef.current;

      setIsPolling(true);
      try {
        const shouldBypassCache =
          noCache || Boolean(forceNoCacheRef && forceNoCacheRef.current);
        if (forceNoCacheRef && forceNoCacheRef.current) {
          forceNoCacheRef.current = false;
        }

        const fresh = await getTask(targetTaskId, {
          noCache: shouldBypassCache,
          signal: controller.signal,
        });

        if (
          !mountedRef.current ||
          controller.signal.aborted ||
          mySeq !== reqSeqRef.current ||
          activeTaskIdRef.current !== targetTaskId
        ) {
          return null;
        }

        errCountRef.current = 0;
        pollCountRef.current += 1;
        setConsecutiveErrors(0);
        setPollError("");

        const current = latestTaskRef.current;
        if (!isNewerOrEqualTask(current, fresh)) {
          return current;
        }

        const prevStatus = current?.status;
        callbacksRef.current.onTaskUpdate?.(fresh);
        if (prevStatus && fresh?.status && prevStatus !== fresh.status) {
          pollCountRef.current = 0;
          callbacksRef.current.onStatusChange?.(fresh, prevStatus);
        }
        return fresh;
      } catch (err) {
        if (err?.name === "AbortError" || !mountedRef.current || mySeq !== reqSeqRef.current) {
          return null;
        }

        if (err?.status === 401) {
          clearTimer();
          setIsPolling(false);
          setPollingPaused(true);
          callbacksRef.current.onAuthError?.(err);
          return null;
        }

        if (err?.status === 404) {
          clearTimer();
          setIsPolling(false);
          setPollingPaused(true);
          callbacksRef.current.onNotFound?.(err, targetTaskId);
          return null;
        }

        errCountRef.current += 1;
        setConsecutiveErrors(errCountRef.current);
        setPollError(err?.message || "Failed to refresh task status.");
        if (errCountRef.current >= MAX_CONSECUTIVE_ERRORS) {
          setPollingPaused(true);
        }
        return null;
      } finally {
        if (mountedRef.current && mySeq === reqSeqRef.current) {
          setIsPolling(false);
        }
        if (abortRef.current === controller) {
          abortRef.current = null;
        }
      }
    },
    [cancelInFlight, clearTimer, forceNoCacheRef]
  );

  // Schedule adaptive polling while task is active, visible, and not paused.
  useEffect(() => {
    clearTimer();
    if (!active || pollingPaused) {
      return undefined;
    }

    let cancelled = false;

    const scheduleNext = () => {
      if (cancelled || !mountedRef.current) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") {
        return;
      }
      if (errCountRef.current >= MAX_CONSECUTIVE_ERRORS) {
        return;
      }
      const delay = computePollDelayMs(pollCountRef.current, errCountRef.current);
      timerRef.current = setTimeout(async () => {
        timerRef.current = null;
        if (cancelled || !mountedRef.current) return;
        const result = await executePoll(taskId);
        if (cancelled || !mountedRef.current) return;
        const nextStatus = result?.status ?? latestTaskRef.current?.status;
        if (isActiveStatus(nextStatus) && errCountRef.current < MAX_CONSECUTIVE_ERRORS) {
          scheduleNext();
        }
      }, delay);
    };

    scheduleNext();

    const handleVisibility = () => {
      if (cancelled || !mountedRef.current) return;
      if (document.visibilityState === "hidden") {
        clearTimer();
        return;
      }
      if (isActiveStatus(latestTaskRef.current?.status) && errCountRef.current < MAX_CONSECUTIVE_ERRORS) {
        clearTimer();
        executePoll(taskId).then((res) => {
          const nextStatus = res?.status ?? latestTaskRef.current?.status;
          if (!cancelled && isActiveStatus(nextStatus) && errCountRef.current < MAX_CONSECUTIVE_ERRORS) {
            scheduleNext();
          }
        });
      }
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibility);
    }

    return () => {
      cancelled = true;
      clearTimer();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibility);
      }
    };
  }, [active, taskId, pollingPaused, clearTimer, executePoll]);

  const resumePolling = useCallback(() => {
    errCountRef.current = 0;
    pollCountRef.current = 0;
    setConsecutiveErrors(0);
    setPollError("");
    setPollingPaused(false);
    if (taskId) {
      executePoll(taskId, { noCache: true });
    }
  }, [taskId, executePoll]);

  const refreshNow = useCallback(
    ({ noCache = true } = {}) => {
      if (!taskId) return Promise.resolve(null);
      clearTimer();
      return executePoll(taskId, { noCache });
    },
    [taskId, clearTimer, executePoll]
  );

  return {
    isPolling,
    pollingPaused,
    pollError,
    consecutiveErrors,
    resumePolling,
    refreshNow,
  };
}
