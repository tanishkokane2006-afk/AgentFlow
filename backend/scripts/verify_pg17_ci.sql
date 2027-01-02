-- Disposable PostgreSQL 17 CI verification script (run AFTER init_local_pg_roles.sql + 000..006).
-- Supplements backend/scripts/smoke_pg17.sql with:
--   * Compatibility checks (001 tasks_status_check replacement, create_task_with_outbox defaults,
--     email_drafts ON DELETE CASCADE vs Phase 4 ON DELETE RESTRICT, zero duplicate indexes).
--   * Full 15-RPC SECURITY DEFINER / search_path / privilege audit (including 006 RPCs).
--   * Full 9-table RLS, owner, and policy audit.
--   * Identity sequence definitions & explicit table/sequence ACL verification.
--   * archive_outbox_events() and get_system_metrics() smoke verification (rolled back).
--
-- DO NOT run against live Supabase or any shared/production database.

BEGIN;

DO $$
DECLARE
    v_res record;
    v_metrics jsonb;
    v_archived integer;
    v_bad text;
    v_count integer;
    v_cascade_ok boolean := false;
    v_restrict_ok boolean := false;
BEGIN
    -- 1. Verify expected 9 public tables exist with RLS enabled, FORCE disabled, 0 policies, owner postgres.
    SELECT count(*) INTO v_count
      FROM pg_class c
     WHERE c.relnamespace = 'public'::regnamespace
       AND c.relkind = 'r';
    ASSERT v_count = 9, format('Expected 9 public tables, found %s', v_count);

    SELECT string_agg(c.relname, ', ') INTO v_bad
      FROM pg_class c
     WHERE c.relnamespace = 'public'::regnamespace
       AND c.relkind = 'r'
       AND (
           pg_get_userbyid(c.relowner) <> 'postgres'
           OR c.relrowsecurity IS NOT TRUE
           OR c.relforcerowsecurity IS TRUE
           OR EXISTS (
               SELECT 1 FROM pg_policies p
                WHERE p.schemaname = 'public' AND p.tablename = c.relname
           )
       );
    ASSERT v_bad IS NULL, format('RLS/owner/policy mismatch on table(s): %s', v_bad);

    -- 2. Verify identity sequences (BIGINT GENERATED ALWAYS, start 1, inc 1, no cycle).
    SELECT count(*) INTO v_count
      FROM pg_sequence seq
      JOIN pg_class s ON s.oid = seq.seqrelid
      JOIN pg_depend d ON d.objid = s.oid AND d.deptype = 'i'
      JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
     WHERE s.relnamespace = 'public'::regnamespace
       AND s.relname IN ('candidates_id_seq', 'job_postings_id_seq')
       AND format_type(a.atttypid, a.atttypmod) = 'bigint'
       AND a.attidentity = 'a'
       AND seq.seqstart = 1
       AND seq.seqincrement = 1
       AND seq.seqcycle = false;
    ASSERT v_count = 2, format('Expected 2 valid BIGINT GENERATED ALWAYS identity sequences, found %s', v_count);

    -- 3. Verify explicit base table & identity sequence ACLs (anon/authenticated denied ALL;
    --    service_role granted EVERY individual privilege using explicit AND checks because
    --    comma-separated privileges in has_*_privilege() evaluate as ANY/OR, not ALL/AND).
    SELECT string_agg(t.table_name, ', ') INTO v_bad
      FROM information_schema.tables t
     WHERE t.table_schema = 'public'
       AND t.table_name IN ('candidates', 'job_postings', 'tasks', 'email_drafts')
       AND (
           has_table_privilege('anon', 'public.' || t.table_name, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR has_table_privilege('authenticated', 'public.' || t.table_name, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR NOT (
               has_table_privilege('service_role', 'public.' || t.table_name, 'SELECT')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'INSERT')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'UPDATE')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'DELETE')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'TRUNCATE')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'REFERENCES')
               AND has_table_privilege('service_role', 'public.' || t.table_name, 'TRIGGER')
           )
       );
    ASSERT v_bad IS NULL, format('Base table ACL mismatch on: %s', v_bad);

    SELECT string_agg(c.relname, ', ') INTO v_bad
      FROM pg_class c
     WHERE c.relnamespace = 'public'::regnamespace
       AND c.relname IN ('candidates_id_seq', 'job_postings_id_seq')
       AND (
           has_sequence_privilege('anon', c.oid, 'SELECT,UPDATE,USAGE')
           OR has_sequence_privilege('authenticated', c.oid, 'SELECT,UPDATE,USAGE')
           OR NOT (
               has_sequence_privilege('service_role', c.oid, 'SELECT')
               AND has_sequence_privilege('service_role', c.oid, 'UPDATE')
               AND has_sequence_privilege('service_role', c.oid, 'USAGE')
           )
       );
    ASSERT v_bad IS NULL, format('Identity sequence ACL mismatch on: %s', v_bad);

    -- 4. Verify zero duplicate index names and exact post-006 index count (46).
    SELECT string_agg(indexname, ', ') INTO v_bad
      FROM (
          SELECT indexname
            FROM pg_indexes
           WHERE schemaname = 'public'
           GROUP BY indexname
          HAVING count(*) > 1
      ) dups;
    ASSERT v_bad IS NULL, format('Duplicate index name(s) found: %s', v_bad);

    SELECT count(*) INTO v_count
      FROM pg_indexes
     WHERE schemaname = 'public';
    ASSERT v_count = 46, format('Expected 46 public indexes after 000..006, found %s', v_count);

    -- 5. Verify all 15 RPCs: owner postgres, SECURITY DEFINER, fixed search_path, service_role-only EXECUTE.
    SELECT count(*) INTO v_count
      FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'public'
       AND p.proname IN (
           'claim_next_task', 'renew_task_lease', 'release_task_lease', 'recover_expired_leases',
           'create_task_with_outbox', 'submit_task_approval_atomic', 'cancel_task_atomic',
           'retry_task_atomic', 'commit_task_transition', 'claim_outbox_events',
           'apply_draft_audit_outbox', 'fail_outbox_event', 'recover_expired_outbox_events',
           'archive_outbox_events', 'get_system_metrics'
       )
       AND pg_get_userbyid(p.proowner) = 'postgres'
       AND p.prosecdef = true
       AND array_to_string(p.proconfig, ',') = 'search_path=public, pg_temp'
       AND has_function_privilege('anon', p.oid, 'EXECUTE') = false
       AND has_function_privilege('authenticated', p.oid, 'EXECUTE') = false
       AND has_function_privilege('service_role', p.oid, 'EXECUTE') = true;
    ASSERT v_count = 15, format('Expected 15 RPCs passing security audit, found %s', v_count);

    -- 6. Compatibility: migration 001 replaced original tasks_status_check cleanly.
    INSERT INTO public.tasks (task_id, session_id, prompt, status)
    VALUES ('ci_q', 's_ci', 'Queued check', 'queued'),
           ('ci_r', 's_ci', 'Retrying check', 'retrying'),
           ('ci_c', 's_ci', 'Cancelled check', 'cancelled');

    BEGIN
        INSERT INTO public.tasks (task_id, session_id, prompt, status)
        VALUES ('ci_bad', 's_ci', 'Bad status check', 'bogus_status');
        RAISE EXCEPTION 'Expected bogus_status to violate tasks_status_check';
    EXCEPTION WHEN check_violation THEN
        NULL;
    END;

    -- 7. Compatibility: create_task_with_outbox works with original tasks NOT NULL & DEFAULTs.
    SELECT * INTO v_res
      FROM public.create_task_with_outbox(
          'ci_rpc', 's_ci_rpc', '00000000-0000-0000-0000-000000000001'::uuid,
          'CI atomic create test', 8, 3, 'ci-idem-1'
      );
    ASSERT (v_res.task_row).plan = '[]'::jsonb, 'Default plan mismatch';
    ASSERT (v_res.task_row).steps = '[]'::jsonb, 'Default steps mismatch';
    ASSERT (v_res.task_row).tool_calls = '[]'::jsonb, 'Default tool_calls mismatch';
    ASSERT (v_res.task_row).step_count = 0, 'Default step_count mismatch';
    ASSERT (v_res.task_row).max_steps = 8, 'Default max_steps mismatch';
    ASSERT (v_res.task_row).created_at IS NOT NULL AND (v_res.task_row).updated_at IS NOT NULL, 'Timestamp default missing';

    -- 8. Compatibility: email_drafts ON DELETE CASCADE coexists with Phase 4 ON DELETE RESTRICT.
    INSERT INTO public.email_drafts (draft_id, task_id, recipients, subject, body, status)
    VALUES ('d_ci_casc', 'ci_q', ARRAY['a@example.com'], 'Subj', 'Long enough body text.', 'pending_approval');
    DELETE FROM public.tasks WHERE task_id = 'ci_q';
    IF NOT EXISTS (SELECT 1 FROM public.email_drafts WHERE draft_id = 'd_ci_casc') THEN
        v_cascade_ok := true;
    END IF;
    ASSERT v_cascade_ok, 'Expected email_drafts ON DELETE CASCADE to remove draft without audit rows';

    INSERT INTO public.email_drafts (draft_id, task_id, recipients, subject, body, status)
    VALUES ('d_ci_rest', 'ci_rpc', ARRAY['a@example.com'], 'Subj', 'Long enough body text.', 'pending_approval');
    BEGIN
        DELETE FROM public.tasks WHERE task_id = 'ci_rpc';
        RAISE EXCEPTION 'Expected ON DELETE RESTRICT to block deleting task with audit rows';
    EXCEPTION WHEN foreign_key_violation THEN
        v_restrict_ok := true;
    END;
    ASSERT v_restrict_ok, 'Expected ON DELETE RESTRICT failure';
    ASSERT EXISTS (SELECT 1 FROM public.email_drafts WHERE draft_id = 'd_ci_rest'), 'Draft must survive blocked delete';

    -- 9. Smoke-check migration 006 RPCs (archive_outbox_events + get_system_metrics).
    UPDATE public.outbox_events
       SET created_at = pg_catalog.now() - interval '30 days'
     WHERE task_id = 'ci_rpc' AND destination = 'event_bus';
    SELECT public.archive_outbox_events('event_bus', 14, 100) INTO v_archived;
    ASSERT v_archived >= 1, format('Expected archive_outbox_events to archive >= 1 aged event_bus row, got %s', v_archived);

    SELECT public.get_system_metrics() INTO v_metrics;
    ASSERT jsonb_typeof(v_metrics) = 'object', 'get_system_metrics() must return a JSON object';
    ASSERT (v_metrics->>'archived_outbox_count')::integer >= 1, 'Expected archived_outbox_count >= 1';

    RAISE NOTICE '[OK] verify_pg17_ci.sql passed (9 tables, 46 indexes, 15 RPCs, ACLs, compat, 006 RPCs).';
END;
$$;

ROLLBACK;
