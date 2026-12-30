-- Migration 004 RPC (UP): Atomic state transitions, lifecycle events, retry history, and outbox processing
--
-- Security model:
--   * SECURITY DEFINER with fixed search_path = public, pg_temp.
--   * All table/function refs schema-qualified (public.* / pg_catalog.*); GREATEST/LEAST/COALESCE unqualified.
--   * EXECUTE revoked from PUBLIC, anon, authenticated and granted ONLY to service_role.
--
-- Depends on: 001..003 and 004_events_logs_outbox.up.sql
-- Rollback: backend/migrations/004_events_outbox_rpc.down.sql

BEGIN;

-- 1. Atomically create a task (pending -> queued), record lifecycle events, and enqueue event_bus outbox row.
CREATE OR REPLACE FUNCTION public.create_task_with_outbox(
    p_task_id text,
    p_session_id text,
    p_user_id uuid,
    p_prompt text,
    p_max_steps integer DEFAULT 8,
    p_max_attempts integer DEFAULT 3,
    p_idempotency_key text DEFAULT NULL
)
RETURNS TABLE(task_row public.tasks, is_replay boolean)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_existing public.tasks;
    v_now timestamptz := pg_catalog.now();
    v_row public.tasks;
    v_clean_idem text := NULLIF(pg_catalog.btrim(COALESCE(p_idempotency_key, '')), '');
BEGIN
    IF v_clean_idem IS NOT NULL AND p_user_id IS NOT NULL THEN
        SELECT t.* INTO v_existing
          FROM public.tasks AS t
         WHERE t.user_id = p_user_id
           AND t.idempotency_key = v_clean_idem
         LIMIT 1;
        IF FOUND THEN
            task_row := v_existing;
            is_replay := true;
            RETURN NEXT;
            RETURN;
        END IF;
    END IF;

    BEGIN
        INSERT INTO public.tasks (
            task_id, session_id, user_id, prompt, status,
            max_steps, max_attempts, attempt_count, idempotency_key,
            queued_at, created_at, updated_at
        )
        VALUES (
            p_task_id, p_session_id, p_user_id, p_prompt, 'queued',
            GREATEST(1, COALESCE(p_max_steps, 8)),
            GREATEST(1, COALESCE(p_max_attempts, 3)),
            0, v_clean_idem,
            v_now, v_now, v_now
        )
        RETURNING * INTO v_row;
    EXCEPTION WHEN unique_violation THEN
        IF v_clean_idem IS NOT NULL AND p_user_id IS NOT NULL THEN
            SELECT t.* INTO v_existing
              FROM public.tasks AS t
             WHERE t.user_id = p_user_id
               AND t.idempotency_key = v_clean_idem
             LIMIT 1;
            IF FOUND THEN
                task_row := v_existing;
                is_replay := true;
                RETURN NEXT;
                RETURN;
            END IF;
        END IF;
        RAISE;
    END;

    INSERT INTO public.task_events (task_id, user_id, event_type, from_status, to_status, actor, idempotency_key, payload, created_at)
    VALUES
        (v_row.task_id, v_row.user_id, 'task.created', NULL, 'pending', 'api', 'created:' || v_row.task_id, '{}'::jsonb, v_now),
        (v_row.task_id, v_row.user_id, 'task.queued', 'pending', 'queued', 'api', 'queued:' || v_row.task_id, '{}'::jsonb, v_now)
    ON CONFLICT (task_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING;

    INSERT INTO public.outbox_events (
        task_id, user_id, event_type, destination, aggregate_key, aggregate_version, dedupe_key, payload, created_at, updated_at
    )
    VALUES (
        v_row.task_id,
        v_row.user_id,
        'task.queued',
        'event_bus',
        v_row.task_id,
        1,
        'event_bus:task.queued:' || v_row.task_id,
        pg_catalog.jsonb_build_object('task_id', v_row.task_id, 'user_id', v_row.user_id, 'status', 'queued'),
        v_now,
        v_now
    )
    ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING;

    task_row := v_row;
    is_replay := false;
    RETURN NEXT;
END;
$$;

-- 2. Atomically record human approval/rejection decision and enqueue task resume + lifecycle events.
CREATE OR REPLACE FUNCTION public.submit_task_approval_atomic(
    p_task_id text,
    p_user_id uuid,
    p_decision text,
    p_note text DEFAULT NULL,
    p_idempotency_key text DEFAULT NULL,
    p_resume_attempts integer DEFAULT 3
)
RETURNS TABLE(outcome text, task_row public.tasks)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_existing public.tasks;
    v_updated public.tasks;
    v_now timestamptz := pg_catalog.now();
    v_clean_idem text := NULLIF(pg_catalog.btrim(COALESCE(p_idempotency_key, '')), '');
BEGIN
    IF p_decision NOT IN ('approved', 'rejected') THEN
        RAISE EXCEPTION 'p_decision must be approved or rejected';
    END IF;

    SELECT t.* INTO v_existing
      FROM public.tasks AS t
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
     FOR UPDATE;

    IF NOT FOUND THEN
        outcome := 'not_found';
        task_row := NULL;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.status = 'cancelled' THEN
        outcome := 'invalid_state';
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_clean_idem IS NOT NULL AND v_existing.approval_idempotency_key = v_clean_idem THEN
        outcome := CASE WHEN v_existing.pending_decision = p_decision THEN 'replay' ELSE 'conflict' END;
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.pending_decision IS NOT NULL THEN
        outcome := CASE WHEN v_existing.pending_decision = p_decision THEN 'replay' ELSE 'conflict' END;
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.status <> 'awaiting_approval' OR v_existing.pending_draft IS NULL THEN
        outcome := 'invalid_state';
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    UPDATE public.tasks AS t
       SET status                   = 'queued',
           pending_decision         = p_decision,
           approval_note            = p_note,
           approval_decided_at      = v_now,
           approval_decided_by      = p_user_id,
           approval_idempotency_key = v_clean_idem,
           worker_id                = NULL,
           lease_token              = NULL,
           lease_expires_at         = NULL,
           heartbeat_at             = NULL,
           next_retry_at            = NULL,
           failure_type             = NULL,
           last_error               = NULL,
           error                    = NULL,
           max_attempts             = GREATEST(t.max_attempts, t.attempt_count + GREATEST(1, COALESCE(p_resume_attempts, 3))),
           queued_at                = v_now,
           updated_at               = v_now
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
       AND t.status = 'awaiting_approval'
       AND t.pending_decision IS NULL
    RETURNING t.* INTO v_updated;

    INSERT INTO public.task_events (task_id, user_id, event_type, from_status, to_status, actor, idempotency_key, payload, created_at)
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.approval_requested',
        'awaiting_approval',
        'queued',
        'user:' || COALESCE(p_user_id::text, 'unknown'),
        'approval:' || v_updated.task_id || ':' || p_decision,
        pg_catalog.jsonb_build_object('decision', p_decision, 'has_note', p_note IS NOT NULL),
        v_now
    )
    ON CONFLICT (task_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING;

    INSERT INTO public.outbox_events (
        task_id, user_id, event_type, destination, aggregate_key, aggregate_version, dedupe_key, payload, created_at, updated_at
    )
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.approval_decided',
        'event_bus',
        v_updated.task_id,
        v_updated.draft_audit_version + 1,
        'event_bus:approval:' || v_updated.task_id || ':' || p_decision,
        pg_catalog.jsonb_build_object('task_id', v_updated.task_id, 'user_id', v_updated.user_id, 'decision', p_decision),
        v_now,
        v_now
    )
    ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING;

    outcome := 'ok';
    task_row := v_updated;
    RETURN NEXT;
END;
$$;

-- 3. Atomically cancel a task and emit task.cancelled lifecycle + event_bus outbox rows.
CREATE OR REPLACE FUNCTION public.cancel_task_atomic(
    p_task_id text,
    p_user_id uuid
)
RETURNS TABLE(outcome text, task_row public.tasks)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_existing public.tasks;
    v_updated public.tasks;
    v_now timestamptz := pg_catalog.now();
BEGIN
    SELECT t.* INTO v_existing
      FROM public.tasks AS t
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
     FOR UPDATE;

    IF NOT FOUND THEN
        outcome := 'not_found';
        task_row := NULL;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.status NOT IN ('pending', 'queued', 'running', 'retrying', 'awaiting_approval') THEN
        outcome := 'invalid_state';
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    UPDATE public.tasks AS t
       SET status       = 'cancelled',
           cancelled_at = v_now,
           updated_at   = v_now
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
       AND t.status = v_existing.status
    RETURNING t.* INTO v_updated;

    INSERT INTO public.task_events (task_id, user_id, event_type, from_status, to_status, actor, payload, created_at)
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.cancelled',
        v_existing.status,
        'cancelled',
        'user:' || COALESCE(p_user_id::text, 'unknown'),
        '{}'::jsonb,
        v_now
    );

    INSERT INTO public.outbox_events (
        task_id, user_id, event_type, destination, aggregate_key, aggregate_version, dedupe_key, payload, created_at, updated_at
    )
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.cancelled',
        'event_bus',
        v_updated.task_id,
        v_updated.attempt_count,
        'event_bus:cancelled:' || v_updated.task_id || ':' || EXTRACT(EPOCH FROM v_now)::bigint::text,
        pg_catalog.jsonb_build_object('task_id', v_updated.task_id, 'user_id', v_updated.user_id, 'from_status', v_existing.status),
        v_now,
        v_now
    )
    ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING;

    outcome := 'ok';
    task_row := v_updated;
    RETURN NEXT;
END;
$$;

-- 4. Atomically retry a failed or non-approval cancelled task and emit task.queued (retry_kind='manual').
CREATE OR REPLACE FUNCTION public.retry_task_atomic(
    p_task_id text,
    p_user_id uuid
)
RETURNS TABLE(outcome text, task_row public.tasks)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_existing public.tasks;
    v_updated public.tasks;
    v_now timestamptz := pg_catalog.now();
BEGIN
    SELECT t.* INTO v_existing
      FROM public.tasks AS t
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
     FOR UPDATE;

    IF NOT FOUND THEN
        outcome := 'not_found';
        task_row := NULL;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.status NOT IN ('failed', 'cancelled') THEN
        outcome := 'invalid_state';
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    IF v_existing.status = 'cancelled' AND v_existing.pending_decision IS NOT NULL THEN
        outcome := 'approval_retry_blocked';
        task_row := v_existing;
        RETURN NEXT;
        RETURN;
    END IF;

    UPDATE public.tasks AS t
       SET status           = 'queued',
           error            = NULL,
           result           = NULL,
           failure_type     = NULL,
           last_error       = NULL,
           next_retry_at    = NULL,
           worker_id        = NULL,
           lease_token      = NULL,
           lease_expires_at = NULL,
           heartbeat_at     = NULL,
           max_attempts     = GREATEST(t.max_attempts, t.attempt_count + 1),
           queued_at        = v_now,
           cancelled_at     = NULL,
           completed_at     = NULL,
           updated_at       = v_now
     WHERE t.task_id = p_task_id
       AND t.user_id = p_user_id
       AND t.status = v_existing.status
    RETURNING t.* INTO v_updated;

    INSERT INTO public.task_events (task_id, user_id, event_type, from_status, to_status, actor, payload, created_at)
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.queued',
        v_existing.status,
        'queued',
        'user:' || COALESCE(p_user_id::text, 'unknown'),
        pg_catalog.jsonb_build_object('retry_kind', 'manual', 'attempt_count', v_updated.attempt_count),
        v_now
    );

    INSERT INTO public.outbox_events (
        task_id, user_id, event_type, destination, aggregate_key, aggregate_version, dedupe_key, payload, created_at, updated_at
    )
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        'task.queued',
        'event_bus',
        v_updated.task_id,
        v_updated.attempt_count,
        'event_bus:manual_retry:' || v_updated.task_id || ':' || pg_catalog.gen_random_uuid()::text,
        pg_catalog.jsonb_build_object('task_id', v_updated.task_id, 'user_id', v_updated.user_id, 'retry_kind', 'manual'),
        v_now,
        v_now
    );

    outcome := 'ok';
    task_row := v_updated;
    RETURN NEXT;
END;
$$;

-- 5. Worker fenced commit: updates public.tasks + task_events + optional task_retry_history
--    + event_bus outbox + self-contained internal_draft_audit outbox (with monotonic draft_audit_version)
--    inside ONE PostgreSQL transaction. Returns FALSE if lease/status fence fails (writes NOTHING).
CREATE OR REPLACE FUNCTION public.commit_task_transition(
    p_task_id text,
    p_worker_id text,
    p_lease_token uuid,
    p_updates jsonb,
    p_event_type text,
    p_event_payload jsonb DEFAULT '{}'::jsonb,
    p_draft_payload jsonb DEFAULT NULL,
    p_retry_record jsonb DEFAULT NULL
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_now timestamptz := pg_catalog.now();
    v_updated public.tasks;
    v_to_status text := p_updates->>'status';
    v_draft_ver bigint := 0;
    v_draft_id text;
    v_draft_status text;
BEGIN
    IF p_task_id IS NULL OR p_worker_id IS NULL OR p_lease_token IS NULL OR v_to_status IS NULL THEN
        RETURN false;
    END IF;

    UPDATE public.tasks AS t
       SET status              = v_to_status,
           plan                = COALESCE(p_updates->'plan', t.plan),
           steps               = COALESCE(p_updates->'steps', t.steps),
           tool_calls          = COALESCE(p_updates->'tool_calls', t.tool_calls),
           pending_draft       = CASE WHEN p_updates ? 'pending_draft' THEN p_updates->'pending_draft' ELSE t.pending_draft END,
           result              = CASE WHEN p_updates ? 'result' THEN p_updates->>'result' ELSE t.result END,
           error               = CASE WHEN p_updates ? 'error' THEN p_updates->>'error' ELSE t.error END,
           step_count          = COALESCE((p_updates->>'step_count')::integer, t.step_count),
           failure_type        = CASE WHEN p_updates ? 'failure_type' THEN p_updates->>'failure_type' ELSE t.failure_type END,
           last_error          = CASE WHEN p_updates ? 'last_error' THEN p_updates->>'last_error' ELSE t.last_error END,
           next_retry_at       = CASE WHEN p_updates ? 'next_retry_at' THEN NULLIF(p_updates->>'next_retry_at', '')::timestamptz ELSE t.next_retry_at END,
           completed_at        = CASE WHEN v_to_status IN ('completed', 'rejected', 'failed') THEN v_now ELSE t.completed_at END,
           draft_audit_version = CASE WHEN p_draft_payload IS NOT NULL THEN t.draft_audit_version + 1 ELSE t.draft_audit_version END,
           worker_id           = NULL,
           lease_token         = NULL,
           lease_expires_at    = NULL,
           heartbeat_at        = NULL,
           updated_at          = v_now
     WHERE t.task_id     = p_task_id
       AND t.worker_id   = p_worker_id
       AND t.lease_token = p_lease_token
       AND t.status      = 'running'
    RETURNING t.* INTO v_updated;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    INSERT INTO public.task_events (
        task_id, user_id, event_type, from_status, to_status, actor, idempotency_key, payload, created_at
    )
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        p_event_type,
        'running',
        v_to_status,
        'worker:' || p_worker_id,
        p_event_type || ':' || v_updated.task_id || ':' || p_lease_token::text,
        COALESCE(p_event_payload, '{}'::jsonb),
        v_now
    )
    ON CONFLICT (task_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING;

    IF p_retry_record IS NOT NULL THEN
        INSERT INTO public.task_retry_history (
            task_id, attempt_number, worker_id, retry_kind, failure_type,
            error_message, backoff_seconds, next_retry_at, created_at
        )
        VALUES (
            v_updated.task_id,
            GREATEST(1, COALESCE((p_retry_record->>'attempt_number')::integer, v_updated.attempt_count)),
            p_worker_id,
            COALESCE(p_retry_record->>'retry_kind', CASE WHEN v_to_status = 'retrying' THEN 'automatic' ELSE 'terminal' END),
            COALESCE(p_retry_record->>'failure_type', 'transient'),
            pg_catalog.substr(COALESCE(p_retry_record->>'error_message', 'Task attempt failed.'), 1, 500),
            NULLIF(p_retry_record->>'backoff_seconds', '')::numeric,
            NULLIF(p_retry_record->>'next_retry_at', '')::timestamptz,
            v_now
        );
    END IF;

    IF p_draft_payload IS NOT NULL THEN
        v_draft_ver := v_updated.draft_audit_version;
        v_draft_id := p_draft_payload->>'draft_id';
        v_draft_status := COALESCE(p_draft_payload->>'status', 'pending_approval');

        INSERT INTO public.outbox_events (
            task_id, user_id, event_type, destination, aggregate_key,
            aggregate_version, dedupe_key, payload, created_at, updated_at
        )
        VALUES (
            v_updated.task_id,
            v_updated.user_id,
            'draft.audit_upsert',
            'internal_draft_audit',
            v_draft_id,
            v_draft_ver,
            'draft_audit:' || v_updated.task_id || ':' || COALESCE(v_draft_id, 'unknown') || ':v' || v_draft_ver::text,
            p_draft_payload || pg_catalog.jsonb_build_object('audit_version', v_draft_ver),
            v_now,
            v_now
        )
        ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING;
    END IF;

    INSERT INTO public.outbox_events (
        task_id, user_id, event_type, destination, aggregate_key,
        aggregate_version, dedupe_key, payload, created_at, updated_at
    )
    VALUES (
        v_updated.task_id,
        v_updated.user_id,
        p_event_type,
        'event_bus',
        v_updated.task_id,
        v_updated.attempt_count,
        'event_bus:' || p_event_type || ':' || v_updated.task_id || ':' || p_lease_token::text,
        pg_catalog.jsonb_build_object('task_id', v_updated.task_id, 'user_id', v_updated.user_id, 'status', v_to_status),
        v_now,
        v_now
    )
    ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING;

    RETURN true;
END;
$$;

-- 6. Claim pending/failed or expired processing outbox events strictly scoped to p_destination.
--    Issues a unique lease_token per claim to fence acks and failure updates.
CREATE OR REPLACE FUNCTION public.claim_outbox_events(
    p_worker_id text,
    p_destination text DEFAULT 'internal_draft_audit',
    p_limit integer DEFAULT 10,
    p_lease_seconds integer DEFAULT 60
)
RETURNS SETOF public.outbox_events
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_limit integer := GREATEST(1, LEAST(COALESCE(p_limit, 10), 100));
    v_lease_secs integer := GREATEST(10, LEAST(COALESCE(p_lease_seconds, 60), 600));
    v_now timestamptz := pg_catalog.now();
BEGIN
    IF p_worker_id IS NULL OR pg_catalog.btrim(p_worker_id) = '' THEN
        RAISE EXCEPTION 'p_worker_id must be a non-empty string';
    END IF;
    IF p_destination IS NULL OR p_destination NOT IN ('internal_draft_audit', 'event_bus') THEN
        RAISE EXCEPTION 'Invalid p_destination: %', COALESCE(p_destination, 'NULL');
    END IF;

    RETURN QUERY
    WITH picked AS (
        SELECT e.event_id
          FROM public.outbox_events AS e
         WHERE e.destination = p_destination
           AND e.attempt_count < e.max_attempts
           AND (
               (e.status IN ('pending', 'failed') AND e.next_attempt_at <= v_now)
               OR (e.status = 'processing' AND e.lease_expires_at IS NOT NULL AND e.lease_expires_at <= v_now)
           )
         ORDER BY e.next_attempt_at ASC, e.created_at ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    )
    UPDATE public.outbox_events AS e
       SET status           = 'processing',
           locked_by        = pg_catalog.btrim(p_worker_id),
           lease_token      = pg_catalog.gen_random_uuid(),
           locked_at        = v_now,
           lease_expires_at = v_now + pg_catalog.make_interval(secs => v_lease_secs),
           attempt_count    = e.attempt_count + 1,
           updated_at       = v_now
      FROM picked
     WHERE e.event_id = picked.event_id
    RETURNING e.*;
END;
$$;

-- 7. Atomically apply a draft.audit_upsert outbox event to public.email_drafts (with monotonic
--    audit_version guard) AND mark the outbox event delivered, fenced by (locked_by, lease_token).
CREATE OR REPLACE FUNCTION public.apply_draft_audit_outbox(
    p_event_id uuid,
    p_worker_id text,
    p_lease_token uuid
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_ev public.outbox_events;
    v_now timestamptz := pg_catalog.now();
    v_payload jsonb;
    v_ver bigint;
    v_recipients text[];
BEGIN
    SELECT e.* INTO v_ev
      FROM public.outbox_events AS e
     WHERE e.event_id    = p_event_id
       AND e.destination = 'internal_draft_audit'
       AND e.locked_by   = p_worker_id
       AND e.lease_token = p_lease_token
       AND e.status      = 'processing'
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN false;
    END IF;

    v_payload := v_ev.payload;
    v_ver := GREATEST(v_ev.aggregate_version, COALESCE((v_payload->>'audit_version')::bigint, 0));

    SELECT ARRAY(SELECT pg_catalog.jsonb_array_elements_text(COALESCE(v_payload->'recipients', '[]'::jsonb)))
      INTO v_recipients;

    INSERT INTO public.email_drafts (
        draft_id, task_id, recipients, subject, body, status, note, audit_version, created_at, updated_at
    )
    VALUES (
        v_payload->>'draft_id',
        v_ev.task_id,
        COALESCE(v_recipients, ARRAY[]::text[]),
        COALESCE(v_payload->>'subject', ''),
        COALESCE(v_payload->>'body', ''),
        COALESCE(v_payload->>'status', 'pending_approval'),
        v_payload->>'note',
        v_ver,
        COALESCE(NULLIF(v_payload->>'created_at', '')::timestamptz, v_now),
        COALESCE(NULLIF(v_payload->>'updated_at', '')::timestamptz, v_now)
    )
    ON CONFLICT (draft_id) DO UPDATE
       SET status        = EXCLUDED.status,
           note          = COALESCE(EXCLUDED.note, public.email_drafts.note),
           audit_version = EXCLUDED.audit_version,
           updated_at    = EXCLUDED.updated_at
     WHERE EXCLUDED.audit_version > public.email_drafts.audit_version
        OR (
            EXCLUDED.audit_version = public.email_drafts.audit_version
            AND EXCLUDED.status = public.email_drafts.status
            AND public.email_drafts.status = 'pending_approval'
        );

    UPDATE public.outbox_events
       SET status           = 'delivered',
           delivered_at     = v_now,
           locked_by        = NULL,
           lease_token      = NULL,
           locked_at        = NULL,
           lease_expires_at = NULL,
           last_error       = NULL,
           updated_at       = v_now
     WHERE event_id    = p_event_id
       AND locked_by   = p_worker_id
       AND lease_token = p_lease_token
       AND status      = 'processing';

    RETURN true;
END;
$$;

-- 8. Record outbox delivery failure fenced by (locked_by, lease_token); move to dead_letter at max_attempts.
CREATE OR REPLACE FUNCTION public.fail_outbox_event(
    p_event_id uuid,
    p_worker_id text,
    p_lease_token uuid,
    p_error text,
    p_backoff_seconds numeric DEFAULT 10
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_ev public.outbox_events;
    v_now timestamptz := pg_catalog.now();
    v_next_status text;
    v_backoff double precision := GREATEST(1.0, LEAST(COALESCE(p_backoff_seconds, 10)::double precision, 3600.0));
BEGIN
    SELECT e.* INTO v_ev
      FROM public.outbox_events AS e
     WHERE e.event_id    = p_event_id
       AND e.locked_by   = p_worker_id
       AND e.lease_token = p_lease_token
       AND e.status      = 'processing'
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    v_next_status := CASE WHEN v_ev.attempt_count >= v_ev.max_attempts THEN 'dead_letter' ELSE 'failed' END;

    UPDATE public.outbox_events
       SET status           = v_next_status,
           locked_by        = NULL,
           lease_token      = NULL,
           locked_at        = NULL,
           lease_expires_at = NULL,
           last_error       = pg_catalog.substr(COALESCE(p_error, 'Outbox delivery failed'), 1, 500),
           next_attempt_at  = CASE WHEN v_next_status = 'failed' THEN v_now + pg_catalog.make_interval(secs => v_backoff) ELSE next_attempt_at END,
           updated_at       = v_now
     WHERE event_id    = p_event_id
       AND locked_by   = p_worker_id
       AND lease_token = p_lease_token
       AND status      = 'processing';

    RETURN v_next_status;
END;
$$;

-- 9. Move exhausted expired outbox events for p_destination to dead_letter.
CREATE OR REPLACE FUNCTION public.recover_expired_outbox_events(
    p_destination text DEFAULT 'internal_draft_audit',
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
    IF p_destination IS NULL OR p_destination NOT IN ('internal_draft_audit', 'event_bus') THEN
        RAISE EXCEPTION 'Invalid p_destination: %', COALESCE(p_destination, 'NULL');
    END IF;

    WITH exhausted AS (
        SELECT e.event_id
          FROM public.outbox_events AS e
         WHERE e.destination = p_destination
           AND e.attempt_count >= e.max_attempts
           AND (
               (e.status = 'processing' AND e.lease_expires_at IS NOT NULL AND e.lease_expires_at <= pg_catalog.now())
               OR e.status IN ('pending', 'failed')
           )
         ORDER BY COALESCE(e.lease_expires_at, e.updated_at, e.created_at) ASC
         LIMIT v_limit
         FOR UPDATE SKIP LOCKED
    )
    UPDATE public.outbox_events AS e
       SET status           = 'dead_letter',
           locked_by        = NULL,
           lease_token      = NULL,
           locked_at        = NULL,
           lease_expires_at = NULL,
           last_error       = COALESCE(e.last_error, 'Maximum outbox delivery attempts exhausted.'),
           updated_at       = pg_catalog.now()
      FROM exhausted
     WHERE e.event_id = exhausted.event_id;

    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END;
$$;

-- Strict least-privilege execution grants
REVOKE ALL ON FUNCTION public.create_task_with_outbox(text, text, uuid, text, integer, integer, text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.submit_task_approval_atomic(text, uuid, text, text, text, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.cancel_task_atomic(text, uuid) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.retry_task_atomic(text, uuid) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.commit_task_transition(text, text, uuid, jsonb, text, jsonb, jsonb, jsonb) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.claim_outbox_events(text, text, integer, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.apply_draft_audit_outbox(uuid, text, uuid) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.fail_outbox_event(uuid, text, uuid, text, numeric) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.recover_expired_outbox_events(text, integer) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.create_task_with_outbox(text, text, uuid, text, integer, integer, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.submit_task_approval_atomic(text, uuid, text, text, text, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.cancel_task_atomic(text, uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.retry_task_atomic(text, uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.commit_task_transition(text, text, uuid, jsonb, text, jsonb, jsonb, jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.claim_outbox_events(text, text, integer, integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.apply_draft_audit_outbox(uuid, text, uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.fail_outbox_event(uuid, text, uuid, text, numeric) TO service_role;
GRANT EXECUTE ON FUNCTION public.recover_expired_outbox_events(text, integer) TO service_role;

COMMIT;
