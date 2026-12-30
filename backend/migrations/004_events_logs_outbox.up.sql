-- Migration 004 (UP): Audit tables (task_events, task_execution_logs, task_retry_history),
--                     transactional outbox (outbox_events), draft aggregate versioning,
--                     and deterministic keyset pagination indexes.
--
-- Retention / Deletion policy:
--   * task_events, task_retry_history, and outbox_events use ON DELETE RESTRICT so deleting a task
--     cannot silently wipe immutable business lifecycle history, retry history, or undelivered events.
--   * task_execution_logs uses ON DELETE CASCADE so verbose diagnostics can be pruned independently
--     by created_at without blocking task cleanup.
--
-- Safe & additive: preserves all existing rows and statuses.
-- Depends on: 001_async_task_statuses.up.sql, 002_worker_leases.up.sql, 003_approval_resume.up.sql
-- Rollback: backend/migrations/004_events_logs_outbox.down.sql

BEGIN;

-- 0. Aggregate version counters preventing stale out-of-order draft audit events from overwriting newer state.
ALTER TABLE public.tasks
    ADD COLUMN IF NOT EXISTS draft_audit_version bigint NOT NULL DEFAULT 0;

ALTER TABLE public.email_drafts
    ADD COLUMN IF NOT EXISTS audit_version bigint NOT NULL DEFAULT 0;

-- 1. Business lifecycle events (immutable, append-only).
CREATE TABLE IF NOT EXISTS public.task_events (
    event_id        uuid        PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
    task_id         text        NOT NULL REFERENCES public.tasks(task_id) ON DELETE RESTRICT,
    user_id         uuid,
    event_type      text        NOT NULL,
    from_status     text,
    to_status       text,
    actor           text        NOT NULL,
    idempotency_key text,
    payload         jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT pg_catalog.now()
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_created
    ON public.task_events (task_id, created_at ASC, event_id ASC);

CREATE INDEX IF NOT EXISTS idx_task_events_user_created
    ON public.task_events (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_task_events_type_created
    ON public.task_events (event_type, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_task_events_task_idem
    ON public.task_events (task_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- 2. Execution diagnostic logs (separate from business lifecycle events; independently prunable).
CREATE TABLE IF NOT EXISTS public.task_execution_logs (
    log_id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id        text        NOT NULL REFERENCES public.tasks(task_id) ON DELETE CASCADE,
    attempt_number integer,
    worker_id      text,
    level          text        NOT NULL,
    component      text        NOT NULL,
    message        text        NOT NULL,
    metadata       jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at     timestamptz NOT NULL DEFAULT pg_catalog.now(),
    CONSTRAINT task_execution_logs_level_check
        CHECK (level = ANY (ARRAY['debug'::text, 'info'::text, 'warning'::text, 'error'::text]))
);

CREATE INDEX IF NOT EXISTS idx_task_logs_task_created
    ON public.task_execution_logs (task_id, created_at ASC, log_id ASC);

CREATE INDEX IF NOT EXISTS idx_task_logs_errors
    ON public.task_execution_logs (level, created_at DESC)
    WHERE level IN ('warning', 'error');

CREATE INDEX IF NOT EXISTS idx_task_logs_created
    ON public.task_execution_logs (created_at DESC);

-- 3. Retry history (strictly actual failed execution attempts; NEVER graceful shutdown/lease release).
CREATE TABLE IF NOT EXISTS public.task_retry_history (
    retry_id        bigint        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id         text          NOT NULL REFERENCES public.tasks(task_id) ON DELETE RESTRICT,
    attempt_number  integer       NOT NULL,
    worker_id       text,
    retry_kind      text          NOT NULL,
    failure_type    text          NOT NULL,
    error_message   text          NOT NULL,
    backoff_seconds numeric(10,3),
    next_retry_at   timestamptz,
    created_at      timestamptz   NOT NULL DEFAULT pg_catalog.now(),
    CONSTRAINT task_retry_history_attempt_check
        CHECK (attempt_number >= 1),
    CONSTRAINT task_retry_history_kind_check
        CHECK (retry_kind = ANY (ARRAY['automatic'::text, 'terminal'::text])),
    CONSTRAINT task_retry_history_failure_type_check
        CHECK (failure_type = ANY (ARRAY['transient'::text, 'timeout'::text, 'permanent'::text]))
);

CREATE INDEX IF NOT EXISTS idx_task_retries_task_attempt
    ON public.task_retry_history (task_id, attempt_number ASC, retry_id ASC);

CREATE INDEX IF NOT EXISTS idx_task_retries_type_created
    ON public.task_retry_history (failure_type, created_at DESC);

-- 4. Transactional outbox (internal_draft_audit processed in Phase 4; event_bus reserved for Phase 6 Kafka).
CREATE TABLE IF NOT EXISTS public.outbox_events (
    event_id          uuid        PRIMARY KEY DEFAULT pg_catalog.gen_random_uuid(),
    task_id           text        NOT NULL REFERENCES public.tasks(task_id) ON DELETE RESTRICT,
    user_id           uuid,
    event_type        text        NOT NULL,
    destination       text        NOT NULL DEFAULT 'internal_draft_audit',
    aggregate_key     text,
    aggregate_version bigint      NOT NULL DEFAULT 0,
    dedupe_key        text,
    payload           jsonb       NOT NULL,
    status            text        NOT NULL DEFAULT 'pending',
    attempt_count     integer     NOT NULL DEFAULT 0,
    max_attempts      integer     NOT NULL DEFAULT 5,
    next_attempt_at   timestamptz NOT NULL DEFAULT pg_catalog.now(),
    locked_by         text,
    lease_token       uuid,
    locked_at         timestamptz,
    lease_expires_at  timestamptz,
    last_error        text,
    delivered_at      timestamptz,
    created_at        timestamptz NOT NULL DEFAULT pg_catalog.now(),
    updated_at        timestamptz NOT NULL DEFAULT pg_catalog.now(),
    CONSTRAINT outbox_events_destination_check
        CHECK (destination = ANY (ARRAY['internal_draft_audit'::text, 'event_bus'::text])),
    CONSTRAINT outbox_events_status_check
        CHECK (status = ANY (ARRAY['pending'::text, 'processing'::text, 'delivered'::text, 'failed'::text, 'dead_letter'::text])),
    CONSTRAINT outbox_events_attempt_bounds_check
        CHECK (attempt_count >= 0 AND max_attempts >= 1),
    CONSTRAINT outbox_events_version_check
        CHECK (aggregate_version >= 0)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_events_dedupe_key
    ON public.outbox_events (dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_outbox_pending_ready
    ON public.outbox_events (destination, next_attempt_at ASC, created_at ASC)
    WHERE status IN ('pending', 'failed');

CREATE INDEX IF NOT EXISTS idx_outbox_expired_locks
    ON public.outbox_events (destination, lease_expires_at ASC)
    WHERE status = 'processing' AND lease_expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_outbox_task_id
    ON public.outbox_events (task_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_outbox_dead_letter
    ON public.outbox_events (updated_at DESC)
    WHERE status = 'dead_letter';

-- 5. Deterministic keyset pagination indexes on public.tasks (created_at DESC, task_id DESC).
CREATE INDEX IF NOT EXISTS idx_tasks_user_created_task_id
    ON public.tasks (user_id, created_at DESC, task_id DESC);

CREATE INDEX IF NOT EXISTS idx_tasks_user_status_created_task_id
    ON public.tasks (user_id, status, created_at DESC, task_id DESC);

-- 6. Enable Row Level Security (0 public policies -> backend service_role only).
ALTER TABLE public.task_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.task_execution_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.task_retry_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.outbox_events ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.task_events FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.task_execution_logs FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.task_retry_history FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.outbox_events FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.task_events TO service_role;
GRANT ALL ON TABLE public.task_execution_logs TO service_role;
GRANT ALL ON TABLE public.task_retry_history TO service_role;
GRANT ALL ON TABLE public.outbox_events TO service_role;

-- Explicit sequence grants for GENERATED ALWAYS AS IDENTITY columns so direct service_role
-- REST inserts (e.g. TaskRepository.append_execution_log) succeed without relying on owner privileges.
REVOKE ALL ON SEQUENCE public.task_execution_logs_log_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.task_retry_history_retry_id_seq FROM PUBLIC, anon, authenticated;
GRANT USAGE, SELECT ON SEQUENCE public.task_execution_logs_log_id_seq TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.task_retry_history_retry_id_seq TO service_role;

COMMIT;
