#!/usr/bin/env python3
"""
scripts/nightly_export.py — Nightly Telemetry Export & Pipeline Trigger
HealthCore · Background Processes (Ticket #DEV-53)

What this script does
---------------------
1. Resolves target_date (yesterday UTC, or TARGET_DATE env override).
2. Checks for a distributed lock (processing) — aborts silently if found.
3. Checks for per-day idempotency (completed for target_date) — skips if already done.
4. Creates a job_runs row (pending → processing).
5. Exports telemetry_events for target_date to data/raw/telemetry_YYYY-MM-DD.csv
   (skips if the file already exists — the CSV is an audit backup, not pipeline input).
6. Triggers data/pipelines/pipeline.py as a subprocess with --month YYYY-MM-01.
7. Updates job_runs to completed or failed.

Trigger
-------
OS crontab (not inside FastAPI). Add to crontab with `crontab -e`:

    0 2 * * * /path/to/.venv/bin/python /path/to/scripts/nightly_export.py >> /var/log/healthcore_nightly.log 2>&1

Runs at 02:00 UTC every night. Using crontab instead of APScheduler keeps the
script completely independent from the API process (Ticket requirement).

Environment variables
---------------------
DATABASE_URL   — loaded from services/api/.env
TARGET_DATE    — optional YYYY-MM-DD override for testing without code changes

Run command
-----------
    python scripts/nightly_export.py
    TARGET_DATE=2026-10-15 python scripts/nightly_export.py
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# sys.path — allow importing services/job_runner from anywhere
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.job_runner.db import (  # noqa: E402
    create_job_run,
    ensure_job_runs_table,
    has_completed_for_date,
    has_processing_lock,
    update_job_run,
)

# ---------------------------------------------------------------------------
# Logging — INFO for normal events, ERROR for exceptions
# Each line: timestamp · job name · message / status
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [nightly_export] %(levelname)s — %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
logger = logging.getLogger("nightly_export")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
JOB_NAME = "nightly_export"
_DATA_RAW_DIR = _REPO_ROOT / "data" / "raw"
_PIPELINE_SCRIPT = _REPO_ROOT / "data" / "pipelines" / "pipeline.py"
_VENV_PYTHON = _REPO_ROOT / "services" / "api" / ".venv" / "bin" / "python"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_target_date() -> date:
    """
    Return the target date to process.

    Default: yesterday in UTC.
    Override: set TARGET_DATE=YYYY-MM-DD to process a specific date without
              modifying the code (useful for backfills and testing).
    """
    raw = os.getenv("TARGET_DATE", "").strip()
    if raw:
        try:
            return date.fromisoformat(raw)
        except ValueError:
            logger.error("TARGET_DATE='%s' is not a valid YYYY-MM-DD date — using yesterday.", raw)
    return datetime.now(timezone.utc).date() - timedelta(days=1)


def _csv_path(target_date: date) -> Path:
    return _DATA_RAW_DIR / f"telemetry_{target_date.isoformat()}.csv"


def _export_csv(target_date: date) -> Path:
    """
    Export telemetry_events for target_date to data/raw/telemetry_YYYY-MM-DD.csv.

    Skips if the file already exists (CSV is an audit backup — the pipeline reads
    from the database, not from this file).

    Uses psycopg2 directly to stay independent from the FastAPI stack.
    """
    import csv
    import os

    import psycopg2
    from dotenv import load_dotenv

    load_dotenv(_REPO_ROOT / "services" / "api" / ".env")
    raw_url = os.getenv("DATABASE_URL", "").replace("postgresql+psycopg2://", "postgresql://", 1)

    output_path = _csv_path(target_date)
    if output_path.exists():
        logger.info("CSV already exists, skipping export: %s", output_path)
        return output_path

    _DATA_RAW_DIR.mkdir(parents=True, exist_ok=True)

    start_dt = datetime.combine(target_date, datetime.min.time()).replace(tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(days=1)

    conn = psycopg2.connect(raw_url)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, "timestamp", service, event_type, level, value, message, tags
                  FROM public.telemetry_events
                 WHERE "timestamp" >= %s
                   AND "timestamp" <  %s
                 ORDER BY "timestamp"
                """,
                (start_dt, end_dt),
            )
            rows = cur.fetchall()
            columns = [desc[0] for desc in cur.description]
    finally:
        conn.close()

    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        writer.writerows(rows)

    logger.info(
        "Exported %d telemetry_events rows for %s → %s",
        len(rows), target_date, output_path,
    )
    return output_path


def _trigger_pipeline(target_date: date) -> None:
    """
    Trigger data/pipelines/pipeline.py as a subprocess for the month containing target_date.

    Uses the venv Python if available, falls back to sys.executable.
    The pipeline reads from the database (not the CSV export) — the subprocess
    call passes --month YYYY-MM-01 as the first day of the target month.
    """
    month_start = target_date.replace(day=1).isoformat()
    python_bin = str(_VENV_PYTHON) if _VENV_PYTHON.exists() else sys.executable
    cmd = [python_bin, str(_PIPELINE_SCRIPT), "--month", month_start]

    logger.info("Triggering pipeline: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)

    if result.returncode != 0:
        raise RuntimeError(
            f"Pipeline subprocess failed (exit {result.returncode}):\n"
            f"{result.stderr.strip() or result.stdout.strip()}"
        )

    logger.info("Pipeline completed successfully for month %s.", month_start)
    if result.stdout.strip():
        for line in result.stdout.strip().splitlines():
            logger.info("[pipeline] %s", line)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    target_date = _resolve_target_date()
    logger.info("Starting — job=%s target_date=%s", JOB_NAME, target_date)

    # Ensure job_runs table exists before any DB operation
    ensure_job_runs_table()

    # --- Distributed lock check ---
    if has_processing_lock(JOB_NAME):
        logger.info(
            "Another instance of '%s' is already processing. Aborting silently.",
            JOB_NAME,
        )
        return

    # --- Per-day idempotency check ---
    if has_completed_for_date(JOB_NAME, target_date):
        logger.info(
            "Job '%s' already completed for %s. Skipping (idempotent).",
            JOB_NAME, target_date,
        )
        return

    # --- Create run record and transition to processing ---
    run_id = create_job_run(JOB_NAME, target_date)
    update_job_run(run_id, "processing")
    logger.info("job_runs row created: id=%s status=processing", run_id)

    error_message: str | None = None
    final_status = "failed"  # default — overwritten on success

    try:
        # Step 1: Export CSV (audit backup only — pipeline reads from DB)
        _export_csv(target_date)

        # Step 2: Trigger the data pipeline as a subprocess
        _trigger_pipeline(target_date)

        final_status = "completed"
        logger.info("job=%s target_date=%s status=completed", JOB_NAME, target_date)

    except Exception as exc:
        error_message = str(exc)
        final_status = "failed"
        logger.error(
            "job=%s target_date=%s status=failed error=%s",
            JOB_NAME, target_date, error_message,
        )

    finally:
        # Guarantee: no row remains in 'processing' after this block executes
        update_job_run(run_id, final_status, error_message)
        logger.info(
            "job_runs updated: id=%s status=%s", run_id, final_status
        )


if __name__ == "__main__":
    main()
