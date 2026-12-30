-- Migration 002 RPC (UP): Atomic task claiming, lease renewal, graceful release, and recovery
--
-- Security model:
--   * SECURITY DEFINER with fixed search_path = public, pg_temp (prevents search-path hijacking).
--   * All table and builtin references are schema-qualified (public.* / pg_catalog.*).
--   * EXECUTE is revoked from PUBLIC, anon, and authenticated, and granted ONLY to service_role.
--   * Owner note: execute this migration as the database owner role (e.g. 'postgres' in Supabase
--     SQL Editor). Verify ownership and grants with the audit query at the bottom of this file.
--
-- Depends on: 001_async_task_statuses.up.sql, 002_worker_leases.up.sql
-- Rollback: backend/migrations/002_worker_claim_rpc.down.sql

BEGIN;

-- 1. Atomically claim ONE runnable task.
--    Enforces attempt_count < max_attempts for ALL candidate states:
--      - queued / retrying (when next_retry_at is null or due)
--      - expired running leases (when lease_expires_at <= now())
--    Uses FOR UPDATE SKIP LOCKED so concurrent callers never claim the same row.
CREATE OR REPLACE FUNCTION public.claim_next_task(
    p_worker_id text,
    p_lease_seconds integer DEFAULT 60
)
RETURNS SETOF public.tasks
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_lease_secs integer := GREATEST(10, LEAST(COALESCE(p_lease_seconds, 60), 600));
    v_task_id text;
BEGIN
    IF p_worker_id IS NULL OR pg_catalog.btrim(p_worker_id) = '' THEN
        RAISE EXCEPTION 'p_worker_id must be a non-empty string';
    END IF;

    SELECT t.task_id
      INTO v_task_id
      FROM public.tasks AS t
     WHERE t.attempt_count < t.max_attempts
       AND (
           (
               t.status IN ('queued', 'retrying')
               AND (t.next_retry_at IS NULL OR t.next_retry_at <= pg_catalog.now())
           )
           OR (
               t.status = 'running'
               AND t.lease_expires_at IS NOT NULL
               AND t.lease_expires_at <= pg_catalog.now()
           )
       )
     ORDER BY
         CASE WHEN t.status = 'running' THEN 0 ELSE 1 END ASC,
         COALESCE(t.next_retry_at, t.queued_at, t.created_at) ASC,
         t.created_at ASC
     LIMIT 1
     FOR UPDATE SKIP LOCKED;

    IF v_task_id IS NULL THEN
        RETURN;
    END IF;

    RETURN QUERY
    UPDATE public.tasks AS t
       SET status           = 'running',
           worker_id        = pg_catalog.btrim(p_worker_id),
           lease_token      = pg_catalog.gen_random_uuid(),
           lease_expires_at = pg_catalog.now() + pg_catalog.make_interval(secs => v_lease_secs),
           heartbeat_at     = pg_catalog.now(),
           started_at       = COALESCE(t.started_at, pg_catalog.now()),
           attempt_count    = t.attempt_count + 1,
           next_retry_at    = NULL,
           updated_at       = pg_catalog.now()
     WHERE t.task_id = v_task_id
    RETURNING t.*;
END;
$$;

-- 2. Renew lease ONLY if caller still owns (task_id, worker_id, lease_token) AND status = 'running'.
--    Returns FALSE if the lease expired & was reclaimed OR if the user cancelled the task.
CREATE OR REPLACE FUNCTION public.renew_task_lease(
    p_task_id text,
    p_worker_id text,
    p_lease_token uuid,
    p_lease_seconds integer DEFAULT 60
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_lease_secs integer := GREATEST(10, LEAST(COALESCE(p_lease_seconds, 60), 600));
    v_rows integer;
BEGIN
    IF p_task_id IS NULL OR p_worker_id IS NULL OR p_lease_token IS NULL THEN
        RETURN false;
    END IF;

    UPDATE public.tasks
       SET lease_expires_at = pg_catalog.now() + pg_catalog.make_interval(secs => v_lease_secs),
           heartbeat_at     = pg_catalog.now(),
           updated_at       = pg_catalog.now()
     WHERE task_id     = p_task_id
       AND worker_id   = p_worker_id
       AND lease_token = p_lease_token
       AND status      = 'running';

    GET DIAGNOSTICS v_rows = ROW_COUNT;
    RETURN v_rows = 1;
END;
$$;

-- 3. Gracefully release a running task back to 'queued' on clean worker shutdown.
--    Fenced by (worker_id, lease_token) AND status = 'running'.
--    Decrements attempt_count by 1 (floored at 0) so graceful shutdowns do NOT consume retry budget.
--    Caller MUST confirm execution has stopped before invoking this function.
CREATE OR REPLACE FUNCTION public.release_task_lease(
    p_task_id text,
    p_worker_id text,
    p_lease_token uuid,
    p_reason text DEFAULT 'Worker shutting down gracefully'
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_rows integer;
BEGIN
    IF p_task_id IS NULL OR p_worker_id IS NULL OR p_lease_token IS NULL THEN
        RETURN false;
    END IF;

    UPDATE public.tasks
       SET status           = 'queued',
           worker_id        = NULL,
           lease_token      = NULL,
           lease_expires_at = NULL,
           heartbeat_at     = NULL,
           attempt_count    = GREATEST(0, attempt_count - 1),
           last_error       = pg_catalog.substr(COALESCE(p_reason, 'Released by worker'), 1, 500),
           queued_at        = pg_catalog.now(),
           updated_at       = pg_catalog.now()
     WHERE task_id     = p_task_id
       AND worker_id   = p_worker_id
       AND lease_token = p_lease_token
       AND status      = 'running';

    GET DIAGNOSTICS v_rows = ROW_COUNT;
    RETURN v_rows = 1;
END;
$$;

-- 4. Consistently fail tasks that have exhausted max_attempts:
--      - Expired running leases (lease_expires_at <= now()) with attempt_count >= max_attempts
--      - Stranded queued/retrying rows with attempt_count >= max_attempts
CREATE OR REPLACE FUNCTION public.recover_expired_leases(
    p_max_batch integer DEFAULT 50
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_limit integer := GREATEST(1, LEAST(COALESCE(p_max_batch, 50), 500));
    v_count integer;
BEGIN
    WITH exhausted AS (
        SELECT task_id
          FROM public.tasks
         WHERE attempt_count >= max_attempts
           AND (
               (
                   status = 'running'
                   AND lease_expires_at IS NOT NULL
                   AND lease_expires_at <= pg_catalog.now()
               )
               OR status IN ('queued', 'retrying')
           )
         ORDER BY COALESCE(lease_expires_at, updated_at, created_at) ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    )
    UPDATE public.tasks AS t
       SET status           = 'failed',
           worker_id        = NULL,
           lease_token      = NULL,
           lease_expires_at = NULL,
           heartbeat_at     = NULL,
           next_retry_at    = NULL,
           failure_type     = COALESCE(t.failure_type, 'transient'),
           error            = COALESCE(t.error, 'Maximum retry attempts exhausted.'),
           last_error       = COALESCE(t.last_error, 'Maximum retry attempts exhausted.'),
           completed_at     = pg_catalog.now(),
           updated_at       = pg_catalog.now()
      FROM exhausted
     WHERE t.task_id = exhausted.task_id;

    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END;
$$;

-- Strict least-privilege execution grants
REVOKE ALL ON FUNCTION public.claim_next_task(text, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.renew_task_lease(text, text, uuid, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_task_lease(text, text, uuid, text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.recover_expired_leases(integer) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.claim_next_task(text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.renew_task_lease(text, text, uuid, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_task_lease(text, text, uuid, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.recover_expired_leases(integer) TO service_role;

COMMIT;

-- Post-apply security verification query (run manually in Supabase SQL Editor):
-- SELECT p.proname,
--        pg_get_userbyid(p.proowner) AS owner,
--        p.prosecdef AS is_security_definer,
--        p.proconfig AS config,
--        has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_exec,
--        has_function_privilege('authenticated', p.oid, 'EXECUTE') AS auth_exec,
--        has_function_privilege('service_role', p.oid, 'EXECUTE') AS service_exec
--   FROM pg_proc p
--   JOIN pg_namespace n ON n.oid = p.pronamespace
--  WHERE n.nspname = 'public'
--    AND p.proname IN ('claim_next_task', 'renew_task_lease', 'release_task_lease', 'recover_expired_leases')
--  ORDER BY p.proname;
