import { useCallback, useEffect, useRef, useState } from "react";

/**
 * Reusable cursor-pagination hook with AbortController cancellation, stale-response guarding,
 * and automatic reset on 422 invalid cursor errors.
 */
export function usePagedResource(fetcher, { limit = 30, onAuthError, onNotFound } = {}) {
  const [items, setItems] = useState([]);
  const [nextCursor, setNextCursor] = useState(null);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");
  const [loadedOnce, setLoadedOnce] = useState(false);

  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const callbacksRef = useRef({ onAuthError, onNotFound });
  callbacksRef.current = { onAuthError, onNotFound };

  const abortRef = useRef(null);
  const seqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const reset = useCallback(() => {
    seqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setItems([]);
    setNextCursor(null);
    setHasMore(false);
    setLoading(false);
    setLoadingMore(false);
    setError("");
    setLoadedOnce(false);
  }, []);

  const loadFirst = useCallback(
    async ({ silent = false } = {}) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const mySeq = ++seqRef.current;

      if (!silent) setLoading(true);
      setError("");

      try {
        const page = await fetcherRef.current({
          limit,
          cursor: null,
          signal: controller.signal,
        });
        if (!mountedRef.current || controller.signal.aborted || mySeq !== seqRef.current) {
          return null;
        }
        setItems(Array.isArray(page?.items) ? page.items : []);
        setNextCursor(page?.next_cursor || null);
        setHasMore(Boolean(page?.has_more && page?.next_cursor));
        setLoadedOnce(true);
        return page;
      } catch (err) {
        if (err?.name === "AbortError" || !mountedRef.current || mySeq !== seqRef.current) {
          return null;
        }
        if (err?.status === 401) {
          callbacksRef.current.onAuthError?.(err);
          return null;
        }
        if (err?.status === 404) {
          callbacksRef.current.onNotFound?.(err);
        }
        setError(err?.message || "Could not load records.");
        return null;
      } finally {
        if (mountedRef.current && mySeq === seqRef.current) {
          setLoading(false);
        }
        if (abortRef.current === controller) abortRef.current = null;
      }
    },
    [limit]
  );

  const loadMore = useCallback(async () => {
    if (!hasMore || !nextCursor || loading || loadingMore) return null;

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const mySeq = ++seqRef.current;

    setLoadingMore(true);
    setError("");

    try {
      const page = await fetcherRef.current({
        limit,
        cursor: nextCursor,
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted || mySeq !== seqRef.current) {
        return null;
      }
      const nextItems = Array.isArray(page?.items) ? page.items : [];
      setItems((prev) => [...prev, ...nextItems]);
      setNextCursor(page?.next_cursor || null);
      setHasMore(Boolean(page?.has_more && page?.next_cursor));
      return page;
    } catch (err) {
      if (err?.name === "AbortError" || !mountedRef.current || mySeq !== seqRef.current) {
        return null;
      }
      if (err?.status === 401) {
        callbacksRef.current.onAuthError?.(err);
        return null;
      }
      if (err?.status === 422) {
        // Invalid or expired cursor: reset and reload page 1 cleanly.
        setNextCursor(null);
        setHasMore(false);
        setError("Pagination cursor expired. Reloaded the latest records.");
        return loadFirst({ silent: false });
      }
      setError(err?.message || "Could not load more records.");
      return null;
    } finally {
      if (mountedRef.current && mySeq === seqRef.current) {
        setLoadingMore(false);
      }
      if (abortRef.current === controller) abortRef.current = null;
    }
  }, [hasMore, nextCursor, loading, loadingMore, limit, loadFirst]);

  return {
    items,
    nextCursor,
    hasMore,
    loading,
    loadingMore,
    error,
    loadedOnce,
    loadFirst,
    loadMore,
    reset,
    setItems,
  };
}
