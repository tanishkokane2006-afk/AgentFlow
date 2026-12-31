-- Migration 000 (UP): Baseline AgentFlow schema (pre-migration 001 state)
--
-- Source of truth: Verbatim read-only metadata recovered from live Supabase PostgreSQL 17.12:
--   * public.candidates, public.job_postings, public.tasks, public.email_drafts
--   * Exact columns, types, nullability, defaults, and BIGINT GENERATED ALWAYS AS IDENTITY
--   * Exact constraints (including tasks_status_check and email_drafts_task_id_fkey ON DELETE CASCADE)
--   * All 18 exact index definitions (4 PK + 2 UNIQUE + 12 secondary)
--   * RLS enabled (FORCE disabled, 0 policies) and explicit table/sequence ACLs
--
-- Usage:
--   * Fresh / empty PostgreSQL 17 installs ONLY (run before 001_async_task_statuses.up.sql).
--   * Existing Supabase installations that already have these 4 base tables should skip 000
--     and start at 001_async_task_statuses.up.sql.
--   * For plain disposable PostgreSQL 17 (outside Supabase), create stub roles
--     (anon, authenticated, service_role) first via backend/scripts/init_local_pg_roles.sql.
--
-- Explicitly excluded from this migration:
--   * No CREATE EXTENSION statements (all UUIDs in 002..006 use built-in pg_catalog.gen_random_uuid()).
--   * No CREATE ROLE / ALTER ROLE statements (Supabase manages roles).
--   * No auth.* / Supabase system schemas or objects (tasks.user_id has no FK).
--   * No ALTER DEFAULT PRIVILEGES changes and no changes to public schema owner/ACL.
--
-- Rollback: backend/migrations/000_base_schema.down.sql

BEGIN;

-- 1. public.candidates
CREATE TABLE IF NOT EXISTS public.candidates (
    id                bigint  GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1 NO CYCLE),
    name              text    NOT NULL,
    email             text    NOT NULL,
    skills            text[]  NOT NULL DEFAULT '{}'::text[],
    cgpa              numeric NOT NULL,
    branch            text    NOT NULL,
    year              integer NOT NULL,
    experience_months integer NOT NULL DEFAULT 0,
    CONSTRAINT candidates_pkey PRIMARY KEY (id),
    CONSTRAINT candidates_email_key UNIQUE (email),
    CONSTRAINT candidates_branch_check
        CHECK ((branch = ANY (ARRAY['CSE'::text, 'IT'::text, 'AI&DS'::text, 'ECE'::text, 'ME'::text]))),
    CONSTRAINT candidates_cgpa_check
        CHECK (((cgpa >= (0)::numeric) AND (cgpa <= (10)::numeric))),
    CONSTRAINT candidates_experience_months_check
        CHECK ((experience_months >= 0))
);

CREATE INDEX IF NOT EXISTS idx_candidates_branch
    ON public.candidates USING btree (branch);

CREATE INDEX IF NOT EXISTS idx_candidates_cgpa
    ON public.candidates USING btree (cgpa DESC);

CREATE INDEX IF NOT EXISTS idx_candidates_skills
    ON public.candidates USING gin (skills);

-- 2. public.job_postings
CREATE TABLE IF NOT EXISTS public.job_postings (
    id              bigint  GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1 NO CYCLE),
    code            text    NOT NULL,
    title           text    NOT NULL,
    department      text    NOT NULL,
    location        text    NOT NULL,
    employment_type text    NOT NULL,
    status          text    NOT NULL,
    skills_required text[]  NOT NULL DEFAULT '{}'::text[],
    min_cgpa        numeric NOT NULL,
    CONSTRAINT job_postings_pkey PRIMARY KEY (id),
    CONSTRAINT job_postings_code_key UNIQUE (code),
    CONSTRAINT job_postings_employment_type_check
        CHECK ((employment_type = ANY (ARRAY['Full-time'::text, 'Internship'::text]))),
    CONSTRAINT job_postings_min_cgpa_check
        CHECK (((min_cgpa >= (0)::numeric) AND (min_cgpa <= (10)::numeric))),
    CONSTRAINT job_postings_status_check
        CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text])))
);

CREATE INDEX IF NOT EXISTS idx_job_postings_employment_type
    ON public.job_postings USING btree (employment_type);

CREATE INDEX IF NOT EXISTS idx_job_postings_skills_required
    ON public.job_postings USING gin (skills_required);

CREATE INDEX IF NOT EXISTS idx_job_postings_status
    ON public.job_postings USING btree (status);

-- 3. public.tasks (pre-migration 001 state; no foreign keys)
CREATE TABLE IF NOT EXISTS public.tasks (
    task_id       text                     NOT NULL,
    session_id    text                     NOT NULL,
    prompt        text                     NOT NULL,
    status        text                     NOT NULL,
    plan          jsonb                    NOT NULL DEFAULT '[]'::jsonb,
    steps         jsonb                    NOT NULL DEFAULT '[]'::jsonb,
    tool_calls    jsonb                    NOT NULL DEFAULT '[]'::jsonb,
    pending_draft jsonb,
    result        text,
    error         text,
    step_count    integer                  NOT NULL DEFAULT 0,
    max_steps     integer                  NOT NULL DEFAULT 8,
    created_at    timestamp with time zone NOT NULL DEFAULT now(),
    updated_at    timestamp with time zone NOT NULL DEFAULT now(),
    user_id       uuid,
    CONSTRAINT tasks_pkey PRIMARY KEY (task_id),
    CONSTRAINT tasks_status_check
        CHECK ((status = ANY (ARRAY[
            'pending'::text,
            'running'::text,
            'awaiting_approval'::text,
            'completed'::text,
            'rejected'::text,
            'failed'::text
        ])))
);

CREATE INDEX IF NOT EXISTS idx_tasks_created_at
    ON public.tasks USING btree (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tasks_session_created
    ON public.tasks USING btree (session_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tasks_status
    ON public.tasks USING btree (status);

CREATE INDEX IF NOT EXISTS idx_tasks_user_created
    ON public.tasks USING btree (user_id, created_at DESC);

-- 4. public.email_drafts (pre-migration 004 state; ON DELETE CASCADE FK to tasks)
CREATE TABLE IF NOT EXISTS public.email_drafts (
    draft_id   text                     NOT NULL,
    task_id    text                     NOT NULL,
    recipients text[]                   NOT NULL,
    subject    text                     NOT NULL,
    body       text                     NOT NULL,
    status     text                     NOT NULL,
    note       text,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    updated_at timestamp with time zone NOT NULL DEFAULT now(),
    CONSTRAINT email_drafts_pkey PRIMARY KEY (draft_id),
    CONSTRAINT email_drafts_status_check
        CHECK ((status = ANY (ARRAY['pending_approval'::text, 'approved'::text, 'rejected'::text]))),
    CONSTRAINT email_drafts_task_id_fkey
        FOREIGN KEY (task_id) REFERENCES public.tasks(task_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_email_drafts_status
    ON public.email_drafts USING btree (status);

CREATE INDEX IF NOT EXISTS idx_email_drafts_task_id
    ON public.email_drafts USING btree (task_id);

-- 5. Row Level Security (enabled, FORCE disabled, zero public policies)
ALTER TABLE public.candidates ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.job_postings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.email_drafts ENABLE ROW LEVEL SECURITY;

-- 6. Explicit table ACLs matching verified live role_table_grants
--    (owner 'postgres' retains grantable ALL; service_role receives non-grantable ALL;
--    PUBLIC, anon, and authenticated receive no privileges even under permissive default ACLs.)
REVOKE ALL ON TABLE public.candidates FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.job_postings FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.tasks FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.email_drafts FROM PUBLIC, anon, authenticated;

GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON TABLE public.candidates TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON TABLE public.job_postings TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON TABLE public.tasks TO service_role;
GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON TABLE public.email_drafts TO service_role;

-- 7. Explicit identity sequence ACLs matching verified live privileges
REVOKE ALL ON SEQUENCE public.candidates_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.job_postings_id_seq FROM PUBLIC, anon, authenticated;

GRANT SELECT, UPDATE, USAGE ON SEQUENCE public.candidates_id_seq TO service_role;
GRANT SELECT, UPDATE, USAGE ON SEQUENCE public.job_postings_id_seq TO service_role;

COMMIT;
