"""
services/job_runner/db.py — Database helpers for the job_runs table.

Functions
---------
create_job_run(job_name, target_date) -> str
    Insert a new row in `pending` status and return its UUID.

update_job_run(run_id, status, error_message=None)
    Transition a row to a new status, setting started_at / finished_at as needed.

has_processing_lock(job_name) -> bool
    True if any row for this job_name is currently in `processing` status.
    This is the distributed lock — no separate lock mechanism is needed.

has_completed_for_date(job_name, target_date) -> bool
    True if a `completed` row already exists for (job_name, target_date).
    Used for per-day idempotency.

Connection
----------
Reads DATABASE_URL from services/api/.env (same source as the API and pipeline).
Uses psycopg2 directly — no ORM — to stay independent of the FastAPI stack.
"""
from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Environment — same .env as the API and pipeline
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_PATH = _REPO_ROOT / "services" / "api" / ".env"
load_dotenv(_ENV_PATH)

_RAW_DB_URL = os.getenv("DATABASE_URL", "")
if not _RAW_DB_URL:
    raise RuntimeError(
        "DATABASE_URL not found. Make sure services/api/.env is populated."
    )

# psycopg2 wants postgresql://, not postgresql+psycopg2://
DATABASE_URL = _RAW_DB_URL.replace("postgresql+psycopg2://", "postgresql://", 1)


def _connect():
    """Return a new psycopg2 connection (caller is responsible for closing)."""
    return psycopg2.connect(DATABASE_URL)


# ---------------------------------------------------------------------------
# DDL — ensure the job_runs table exists (idempotent)
# ---------------------------------------------------------------------------

_DDL = """
DO $$ BEGIN
    CREATE TYPE public.job_status AS ENUM ('pending', 'processing', 'completed', 'failed');
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

CREATE TABLE IF NOT EXISTS public.job_runs (
    id            uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
    job_name      text         NOT NULL,
    target_date   date         NOT NULL,
    status        public.job_status NOT NULL DEFAULT 'pending',
    started_at    timestamptz,
    finished_at   timestamptz,
    error_message text,
    created_at    timestamptz  NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_job_runs_name_date
    ON public.job_runs (job_name, target_date);

CREATE INDEX IF NOT EXISTS ix_job_runs_created_at
    ON public.job_runs (created_at DESC);
"""


def ensure_job_runs_table() -> None:
    """Create the job_runs table if it does not already exist."""
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(_DDL)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def create_job_run(job_name: str, target_date: date) -> str:
    """
    Insert a new job_runs row in `pending` status.

    Returns the UUID string of the new row.
    """
    run_id = str(uuid.uuid4())
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.job_runs
                        (id, job_name, target_date, status, created_at)
                    VALUES (%s, %s, %s, 'pending', %s)
                    """,
                    (run_id, job_name, target_date, datetime.now(timezone.utc)),
                )
    finally:
        conn.close()
    return run_id


def update_job_run(
    run_id: str,
    status: str,
    error_message: str | None = None,
) -> None:
    """
    Transition a job_runs row to a new status.

    - `processing` → sets started_at = now()
    - `completed` or `failed` → sets finished_at = now()
    - `error_message` is stored only for `failed` rows.
    """
    now = datetime.now(timezone.utc)
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                if status == "processing":
                    cur.execute(
                        """
                        UPDATE public.job_runs
                           SET status     = 'processing',
                               started_at = %s
                         WHERE id = %s
                        """,
                        (now, run_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE public.job_runs
                           SET status        = %s,
                               finished_at   = %s,
                               error_message = %s
                         WHERE id = %s
                        """,
                        (status, now, error_message, run_id),
                    )
    finally:
        conn.close()


def has_processing_lock(job_name: str) -> bool:
    """
    Return True if any row for `job_name` currently has status = 'processing'.

    This IS the distributed lock — no separate mechanism is needed.
    A second script instance finding this returns True → aborts silently.
    """
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1
                  FROM public.job_runs
                 WHERE job_name = %s
                   AND status   = 'processing'
                 LIMIT 1
                """,
                (job_name,),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


def has_completed_for_date(job_name: str, target_date: date) -> bool:
    """
    Return True if a `completed` row already exists for (job_name, target_date).

    This provides per-day idempotency: running the script twice for the same
    date skips the export and pipeline trigger on the second run.
    """
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1
                  FROM public.job_runs
                 WHERE job_name    = %s
                   AND target_date = %s
                   AND status      = 'completed'
                 LIMIT 1
                """,
                (job_name, target_date),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()
