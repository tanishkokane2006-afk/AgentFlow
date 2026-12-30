-- Migration 004 RPC (DOWN): Drop atomic lifecycle and outbox RPC functions

BEGIN;

DROP FUNCTION IF EXISTS public.recover_expired_outbox_events(text, integer);
DROP FUNCTION IF EXISTS public.fail_outbox_event(uuid, text, uuid, text, numeric);
DROP FUNCTION IF EXISTS public.apply_draft_audit_outbox(uuid, text, uuid);
DROP FUNCTION IF EXISTS public.claim_outbox_events(text, text, integer, integer);
DROP FUNCTION IF EXISTS public.commit_task_transition(text, text, uuid, jsonb, text, jsonb, jsonb, jsonb);
DROP FUNCTION IF EXISTS public.retry_task_atomic(text, uuid);
DROP FUNCTION IF EXISTS public.cancel_task_atomic(text, uuid);
DROP FUNCTION IF EXISTS public.submit_task_approval_atomic(text, uuid, text, text, text, integer);
DROP FUNCTION IF EXISTS public.create_task_with_outbox(text, text, uuid, text, integer, integer, text);

COMMIT;
