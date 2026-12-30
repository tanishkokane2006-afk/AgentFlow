-- Migration 006 (UP): Outbox retention archive table, safe archival RPC, and aggregate metrics RPC
--
-- Purpose:
--   * Because Phase 6 (Kafka) is intentionally skipped, destination='event_bus' outbox rows
--     accumulate in public.outbox_events with status='pending'. Moving aged event_bus rows
--     (and aged delivered internal_draft_audit rows) into public.outbox_events_archive keeps
--     the hot outbox table small while preserving 100% of event payloads for audit or replay.
--   * public.task_events and public.task_retry_history are NEVER touched by archival.
--   * public.get_system_metrics() returns compact aggregate counts (zero PII) for observability.
--
-- Safe & additive: preserves all existing rows.
-- Depends on: 001..005
-- Rollback: backend/migrations/006_observability_and_retention.down.sql

BEGIN;

-- 1. Archive table mirroring public.outbox_events with archived_at timestamp.
CREATE TABLE IF NOT EXISTS public.outbox_events_archive (
    event_id          uuid        PRIMARY KEY,
    task_id           text        NOT NULL,
    user_id           uuid,
    event_type        text        NOT NULL,
    destination       text        NOT NULL,
    aggregate_key     text,
    aggregate_version bigint      NOT NULL,
    dedupe_key        text,
    payload           jsonb       NOT NULL,
    status            text        NOT NULL,
    attempt_count     integer     NOT NULL,
    max_attempts      integer     NOT NULL,
    next_attempt_at   timestamptz NOT NULL,
    locked_by         text,
    lease_token       uuid,
    locked_at         timestamptz,
    lease_expires_at  timestamptz,
    last_error        text,
    delivered_at      timestamptz,
    created_at        timestamptz NOT NULL,
    updated_at        timestamptz NOT NULL,
    archived_at       timestamptz NOT NULL DEFAULT pg_catalog.now()
);

CREATE INDEX IF NOT EXISTS idx_outbox_archive_task_id
    ON public.outbox_events_archive (task_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_outbox_archive_dest_archived
    ON public.outbox_events_archive (destination, archived_at DESC);

ALTER TABLE public.outbox_events_archive ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.outbox_events_archive FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE public.outbox_events_archive TO service_role;

-- 2. Safely archive aged outbox rows in bounded batches (NEVER touches active/failed/dead_letter internal_draft_audit).
CREATE OR REPLACE FUNCTION public.archive_outbox_events(
    p_destination text DEFAULT 'event_bus',
    p_older_than_days integer DEFAULT 14,
    p_max_batch integer DEFAULT 500
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_days integer := GREATEST(1, LEAST(COALESCE(p_older_than_days, 14), 3650));
    v_limit integer := GREATEST(1, LEAST(COALESCE(p_max_batch, 500), 5000));
    v_cutoff timestamptz := pg_catalog.now() - pg_catalog.make_interval(days => v_days);
    v_moved integer := 0;
BEGIN
    IF p_destination IS NULL OR p_destination NOT IN ('event_bus', 'internal_draft_audit') THEN
        RAISE EXCEPTION 'Invalid p_destination: %', COALESCE(p_destination, 'NULL');
    END IF;

    WITH doomed AS (
        SELECT e.event_id
          FROM public.outbox_events AS e
         WHERE e.destination = p_destination
           AND e.created_at <= v_cutoff
           AND (
               (p_destination = 'event_bus' AND e.status = 'pending')
               OR (p_destination = 'internal_draft_audit' AND e.status = 'delivered')
           )
         ORDER BY e.created_at ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    ),
    deleted AS (
        DELETE FROM public.outbox_events AS e
         USING doomed
         WHERE e.event_id = doomed.event_id
        RETURNING e.*
    )
    INSERT INTO public.outbox_events_archive (
        event_id, task_id, user_id, event_type, destination, aggregate_key,
        aggregate_version, dedupe_key, payload, status, attempt_count,
        max_attempts, next_attempt_at, locked_by, lease_token, locked_at,
        lease_expires_at, last_error, delivered_at, created_at, updated_at,
        archived_at
    )
    SELECT
        d.event_id, d.task_id, d.user_id, d.event_type, d.destination, d.aggregate_key,
        d.aggregate_version, d.dedupe_key, d.payload, d.status, d.attempt_count,
        d.max_attempts, d.next_attempt_at, d.locked_by, d.lease_token, d.locked_at,
        d.lease_expires_at, d.last_error, d.delivered_at, d.created_at, d.updated_at,
        pg_catalog.now()
      FROM deleted AS d
    ON CONFLICT (event_id) DO NOTHING;

    GET DIAGNOSTICS v_moved = ROW_COUNT;
    RETURN v_moved;
END;
$$;

-- 3. Compact aggregate system metrics snapshot (zero PII, zero per-row REST scans).
CREATE OR REPLACE FUNCTION public.get_system_metrics()
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tasks_by_status jsonb;
    v_expired_leases bigint;
    v_retry_records bigint;
    v_outbox_counts jsonb;
    v_dead_letters bigint;
    v_oldest_bus_age double precision;
    v_archived_count bigint;
BEGIN
    SELECT COALESCE(pg_catalog.jsonb_object_agg(status, cnt), '{}'::jsonb)
      INTO v_tasks_by_status
      FROM (
          SELECT status, count(*)::bigint AS cnt
            FROM public.tasks
           GROUP BY status
      ) AS t;

    SELECT count(*)::bigint
      INTO v_expired_leases
      FROM public.tasks
     WHERE status = 'running'
       AND lease_expires_at IS NOT NULL
       AND lease_expires_at <= pg_catalog.now();

    SELECT count(*)::bigint
      INTO v_retry_records
      FROM public.task_retry_history;

    SELECT COALESCE(pg_catalog.jsonb_object_agg(key, cnt), '{}'::jsonb)
      INTO v_outbox_counts
      FROM (
          SELECT destination || ':' || status AS key, count(*)::bigint AS cnt
            FROM public.outbox_events
           GROUP BY destination, status
      ) AS o;

    SELECT count(*)::bigint
      INTO v_dead_letters
      FROM public.outbox_events
     WHERE status = 'dead_letter';

    SELECT COALESCE(EXTRACT(EPOCH FROM (pg_catalog.now() - min(created_at)))::double precision, 0.0)
      INTO v_oldest_bus_age
      FROM public.outbox_events
     WHERE destination = 'event_bus'
       AND status = 'pending';

    SELECT count(*)::bigint
      INTO v_archived_count
      FROM public.outbox_events_archive;

    RETURN pg_catalog.jsonb_build_object(
        'tasks_by_status', v_tasks_by_status,
        'expired_running_leases', v_expired_leases,
        'total_retry_records', v_retry_records,
        'outbox_by_dest_status', v_outbox_counts,
        'dead_letter_count', v_dead_letters,
        'oldest_event_bus_age_seconds', pg_catalog.round(v_oldest_bus_age::numeric, 2),
        'archived_outbox_count', v_archived_count
    );
END;
$$;

REVOKE ALL ON FUNCTION public.archive_outbox_events(text, integer, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_system_metrics() FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.archive_outbox_events(text, integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_system_metrics() TO service_role;

COMMIT;
