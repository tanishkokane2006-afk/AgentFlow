-- Migration 004 (DOWN): Drop audit tables, transactional outbox, versioning columns, and pagination indexes
-- WARNING: Dropping these tables permanently removes recorded lifecycle events, logs, retry history,
--          and any undelivered outbox events. Archive before rolling back in production.

BEGIN;

DROP INDEX IF EXISTS public.idx_tasks_user_status_created_task_id;
DROP INDEX IF EXISTS public.idx_tasks_user_created_task_id;

DROP TABLE IF EXISTS public.outbox_events;
DROP TABLE IF EXISTS public.task_retry_history;
DROP TABLE IF EXISTS public.task_execution_logs;
DROP TABLE IF EXISTS public.task_events;

ALTER TABLE public.email_drafts
    DROP COLUMN IF EXISTS audit_version;

ALTER TABLE public.tasks
    DROP COLUMN IF EXISTS draft_audit_version;

COMMIT;
