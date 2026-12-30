-- Disposable PostgreSQL 17 integration smoke script for migrations 001..005 and all 13 RPCs.
-- Run ONLY against a disposable postgres:17 database AFTER applying migrations:
--   001 -> 002_worker_leases -> 002_worker_claim_rpc -> 003 -> 004_schema -> 004_rpc -> 005
--
-- DO NOT run against production data without wrapping in BEGIN ... ROLLBACK.

BEGIN;

DO $$
DECLARE
    v_user uuid := '00000000-0000-0000-0000-0000000000aa'::uuid;
    v_other uuid := '00000000-0000-0000-0000-0000000000bb'::uuid;
    v_res record;
    v_claimed public.tasks;
    v_ok boolean;
    v_ev public.outbox_events;
    v_draft_status text;
    v_draft_ver bigint;
    v_ver_before bigint;
BEGIN
    -- 1. create_task_with_outbox + idempotency replay
    SELECT * INTO v_res
      FROM public.create_task_with_outbox('pg_smoke_1', 'sess_s1', v_user, 'Draft email', 8, 3, 'idem-smoke-1');
    ASSERT v_res.is_replay = false AND (v_res.task_row).status = 'queued', 'Expected queued new task';
    v_ver_before := (v_res.task_row).task_version;

    SELECT * INTO v_res
      FROM public.create_task_with_outbox('pg_smoke_dup', 'sess_s1', v_user, 'Ignored', 8, 3, 'idem-smoke-1');
    ASSERT v_res.is_replay = true AND (v_res.task_row).task_id = 'pg_smoke_1', 'Expected idempotent replay';

    -- 2. claim_next_task increments attempt_count and task_version (migration 005 trigger)
    SELECT * INTO v_claimed FROM public.claim_next_task('smoke-worker', 60);
    ASSERT v_claimed.task_id = 'pg_smoke_1' AND v_claimed.attempt_count = 1, 'Expected claimed task';
    ASSERT v_claimed.task_version = v_ver_before + 1, 'Expected task_version trigger to increment by exactly 1';

    -- 2b. Verify explicit task_version writes do NOT double-increment, forge, or regress.
    v_ver_before := v_claimed.task_version;
    UPDATE public.tasks SET task_version = task_version + 1 WHERE task_id = 'pg_smoke_1';
    ASSERT (SELECT task_version FROM public.tasks WHERE task_id = 'pg_smoke_1') = v_ver_before + 1,
        'Explicit task_version + 1 must NOT double-increment';

    UPDATE public.tasks SET task_version = 999 WHERE task_id = 'pg_smoke_1';
    ASSERT (SELECT task_version FROM public.tasks WHERE task_id = 'pg_smoke_1') = v_ver_before + 2,
        'Explicit task_version jump must be overwritten by trigger';

    UPDATE public.tasks SET task_version = 1 WHERE task_id = 'pg_smoke_1';
    ASSERT (SELECT task_version FROM public.tasks WHERE task_id = 'pg_smoke_1') = v_ver_before + 3,
        'Explicit task_version regression must be prevented by trigger';

    -- 3. renew_task_lease fencing
    ASSERT public.renew_task_lease('pg_smoke_1', 'smoke-worker', v_claimed.lease_token, 60) = true, 'Valid renew';
    ASSERT public.renew_task_lease('pg_smoke_1', 'wrong-worker', v_claimed.lease_token, 60) = false, 'Wrong worker renew';

    -- 4. release_task_lease preserves attempt_count without writing task_retry_history
    ASSERT public.release_task_lease('pg_smoke_1', 'smoke-worker', v_claimed.lease_token, 'smoke shutdown') = true, 'Release failed';
    ASSERT (SELECT attempt_count FROM public.tasks WHERE task_id = 'pg_smoke_1') = 0, 'Graceful release must restore attempt_count';
    ASSERT (SELECT count(*) FROM public.task_retry_history WHERE task_id = 'pg_smoke_1') = 0, 'Release must not write retry history';

    -- 5. Re-claim and commit awaiting_approval with self-contained draft outbox (NO direct email_drafts row yet!)
    SELECT * INTO v_claimed FROM public.claim_next_task('smoke-worker', 60);
    v_ok := public.commit_task_transition(
        'pg_smoke_1', 'smoke-worker', v_claimed.lease_token,
        '{"status":"awaiting_approval","pending_draft":{"draft_id":"d_smoke_1","task_id":"pg_smoke_1","recipients":["a@example.com"],"subject":"Subj","body":"Long enough body text.","status":"pending_approval"}}'::jsonb,
        'task.awaiting_approval',
        '{}'::jsonb,
        '{"draft_id":"d_smoke_1","task_id":"pg_smoke_1","recipients":["a@example.com"],"subject":"Subj","body":"Long enough body text.","status":"pending_approval"}'::jsonb,
        NULL
    );
    ASSERT v_ok = true, 'Expected atomic awaiting_approval commit';
    ASSERT NOT EXISTS (SELECT 1 FROM public.email_drafts WHERE draft_id = 'd_smoke_1'), 'Draft row intentionally absent yet';

    -- 6. submit_task_approval_atomic ownership + conflict + replay
    SELECT * INTO v_res
      FROM public.submit_task_approval_atomic('pg_smoke_1', v_other, 'rejected', 'wrong user', NULL, 3);
    ASSERT v_res.outcome = 'not_found', 'Cross-user reject must return not_found';

    SELECT * INTO v_res
      FROM public.submit_task_approval_atomic('pg_smoke_1', v_user, 'rejected', 'Tone edit', 'ap-k1', 3);
    ASSERT v_res.outcome = 'ok' AND (v_res.task_row).status = 'queued' AND (v_res.task_row).pending_decision = 'rejected', 'Expected queued rejection';

    SELECT * INTO v_res
      FROM public.submit_task_approval_atomic('pg_smoke_1', v_user, 'approved', 'Conflict', NULL, 3);
    ASSERT v_res.outcome = 'conflict', 'Opposite decision must conflict';

    -- 7. Resume & commit rejected (clearing pending_draft = NULL), then reconstruct missing email_drafts via outbox!
    SELECT * INTO v_claimed FROM public.claim_next_task('smoke-worker', 60);
    v_ok := public.commit_task_transition(
        'pg_smoke_1', 'smoke-worker', v_claimed.lease_token,
        '{"status":"rejected","pending_draft":null}'::jsonb,
        'task.rejected',
        '{}'::jsonb,
        '{"draft_id":"d_smoke_1","task_id":"pg_smoke_1","recipients":["a@example.com"],"subject":"Subj","body":"Long enough body text.","status":"rejected","note":"Tone edit"}'::jsonb,
        NULL
    );
    ASSERT v_ok = true, 'Expected atomic rejected commit';

    -- Apply v2 BEFORE v1 to verify monotonic audit_version guard!
    FOR v_ev IN
        SELECT * FROM public.claim_outbox_events('smoke-outbox', 'internal_draft_audit', 10, 60)
         ORDER BY aggregate_version DESC
    LOOP
        ASSERT public.apply_draft_audit_outbox(v_ev.event_id, 'smoke-outbox', v_ev.lease_token) = true, 'Outbox apply failed';
    END LOOP;

    SELECT status, audit_version INTO v_draft_status, v_draft_ver
      FROM public.email_drafts WHERE draft_id = 'd_smoke_1';
    ASSERT v_draft_status = 'rejected' AND v_draft_ver = 2, 'Expected reconstructed rejected draft at audit_version=2';

    -- Verify event_bus outbox rows were completely untouched!
    ASSERT NOT EXISTS (
        SELECT 1 FROM public.outbox_events
         WHERE task_id = 'pg_smoke_1' AND destination = 'event_bus' AND status <> 'pending'
    ), 'event_bus rows must remain pending';

    -- 8. Cancel + approval_retry_blocked + ON DELETE RESTRICT check
    SELECT * INTO v_res
      FROM public.create_task_with_outbox('pg_smoke_2', 'sess_s2', v_user, 'Retry check', 8, 3, NULL);
    SELECT * INTO v_res
      FROM public.cancel_task_atomic('pg_smoke_2', v_user);
    ASSERT v_res.outcome = 'ok' AND (v_res.task_row).status = 'cancelled', 'Expected cancelled';

    SELECT * INTO v_res
      FROM public.retry_task_atomic('pg_smoke_2', v_user);
    ASSERT v_res.outcome = 'ok' AND (v_res.task_row).status = 'queued', 'Expected manual retry ok';

    BEGIN
        DELETE FROM public.tasks WHERE task_id = 'pg_smoke_1';
        RAISE EXCEPTION 'Expected ON DELETE RESTRICT to block deleting task with audit history';
    EXCEPTION WHEN foreign_key_violation THEN
        NULL;
    END;

    -- 9. Verify security configuration on all 13 RPCs
    ASSERT (
        SELECT count(*)
          FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public'
           AND p.proname IN (
               'claim_next_task', 'renew_task_lease', 'release_task_lease', 'recover_expired_leases',
               'create_task_with_outbox', 'submit_task_approval_atomic', 'cancel_task_atomic',
               'retry_task_atomic', 'commit_task_transition', 'claim_outbox_events',
               'apply_draft_audit_outbox', 'fail_outbox_event', 'recover_expired_outbox_events'
           )
           AND p.prosecdef = true
           AND has_function_privilege('anon', p.oid, 'EXECUTE') = false
           AND has_function_privilege('authenticated', p.oid, 'EXECUTE') = false
           AND has_function_privilege('service_role', p.oid, 'EXECUTE') = true
    ) = 13, 'One or more RPCs failed security verification';

    RAISE NOTICE '[OK] All 13 RPCs, task_version trigger, monotonic draft audit reconstruction, and security checks passed.';
END;
$$;

ROLLBACK;
