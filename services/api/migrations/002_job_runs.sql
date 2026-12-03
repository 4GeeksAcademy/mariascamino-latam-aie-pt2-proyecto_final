-- 002_job_runs.sql — Nightly job orchestration table (Background Processes milestone)
--
-- Idempotent: safe to run more than once.
-- Paste into the Supabase SQL editor or run via the migration script.
--
-- Architecture note:
--   job_runs ≠ pipeline_runs (Milestone 6).
--   job_runs tracks the nightly orchestration script (CSV export + pipeline trigger).
--   pipeline_runs tracks the internal ETL phases (extract / transform / load).
--   They coexist without duplication of responsibilities.

-- ---------------------------------------------------------------------------
-- Status enum
-- ---------------------------------------------------------------------------

DO $$ BEGIN
    CREATE TYPE public.job_status AS ENUM ('pending', 'processing', 'completed', 'failed');
EXCEPTION
    WHEN duplicate_object THEN NULL;  -- already exists, ignore
END $$;

-- ---------------------------------------------------------------------------
-- Main table
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS public.job_runs (
    id            uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
    job_name      text         NOT NULL,
    target_date   date         NOT NULL,          -- the calendar date being processed (UTC)
    status        public.job_status NOT NULL DEFAULT 'pending',
    started_at    timestamptz,
    finished_at   timestamptz,
    error_message text,
    created_at    timestamptz  NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------

-- Primary idempotency / lock check: (job_name, target_date) must be fast.
CREATE INDEX IF NOT EXISTS ix_job_runs_name_date
    ON public.job_runs (job_name, target_date);

-- Secondary: listing recent runs in the UI or logs.
CREATE INDEX IF NOT EXISTS ix_job_runs_created_at
    ON public.job_runs (created_at DESC);

-- ---------------------------------------------------------------------------
-- Comments
-- ---------------------------------------------------------------------------

COMMENT ON TABLE  public.job_runs                IS 'Execution log for nightly background jobs (CSV export + pipeline trigger).';
COMMENT ON COLUMN public.job_runs.job_name       IS 'Identifier for the job type, e.g. ''nightly_export''.';
COMMENT ON COLUMN public.job_runs.target_date    IS 'The calendar date (UTC) being processed — used for per-day idempotency.';
COMMENT ON COLUMN public.job_runs.status         IS 'pending → processing → completed | failed. processing acts as the distributed lock.';
COMMENT ON COLUMN public.job_runs.error_message  IS 'Exception message if status = failed; NULL otherwise.';
