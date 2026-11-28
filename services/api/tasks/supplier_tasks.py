"""
tasks/supplier_tasks.py — Async Celery tasks for the Supplier module.

Selected for async conversion: supplier analytics report generation.

Justification
-------------
GET /suppliers + analytics was the heaviest synchronous operation in the API:
- It scans the full TinyDB suppliers collection.
- Aggregates data across multiple dimensions (country, category, status, rate).
- In production this would involve external API calls for rate validation and
  audit trail generation — operations that can take 2-10 seconds per supplier.
Running this synchronously would block the FastAPI event loop for every request,
degrading response times for all concurrent users. Converting it to an async
Celery task returns a task_id in <50ms and processes in the background.

Retry policy
------------
max_retries=3, with exponential backoff: 10s → 20s → 40s.
After 3 consecutive failures the task calls on_failure() which writes the
failure to the Dead Letter Queue (TinyDB `dead_letter_queue` table).

Messages are lightweight
------------------------
The task receives only optional filter parameters (strings), never a data blob.
It fetches the supplier data itself from TinyDB inside the worker.
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from celery import Task
from celery.exceptions import MaxRetriesExceededError

# ---------------------------------------------------------------------------
# sys.path so the task can import from services/api/ when run as a worker
# ---------------------------------------------------------------------------
_API_DIR = Path(__file__).resolve().parents[1]
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from celery_app import app  # noqa: E402
from database import dlq_table, suppliers_table  # noqa: E402

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Dead Letter Queue helper
# ---------------------------------------------------------------------------

def _write_to_dlq(
    task_id: str,
    task_name: str,
    attempt: int,
    error: str,
) -> None:
    """Record a permanently failed task in the dead_letter_queue TinyDB table."""
    dlq_table.insert({
        "task_id": task_id,
        "task_name": task_name,
        "attempt": attempt,
        "error": error,
        "failed_at": datetime.now(timezone.utc).isoformat(),
    })
    logger.error(
        "DLQ | task_id=%s task=%s attempt=%d error=%s",
        task_id, task_name, attempt, error,
    )


# ---------------------------------------------------------------------------
# Task
# ---------------------------------------------------------------------------

@app.task(
    bind=True,
    name="tasks.supplier_tasks.generate_supplier_report",
    max_retries=3,
    # Lightweight message: only filter params, never a data blob
    # The task fetches suppliers itself from TinyDB inside the worker
)
def generate_supplier_report(
    self: Task,
    country: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """
    Generate a supplier analytics report asynchronously.

    Parameters (kept lightweight — identifiers/filters only, no data blobs):
        country  — optional ISO country filter ("USA", "UK", …)
        category — optional category filter

    Returns a dict with aggregated KPIs:
        total, by_country, by_category, by_status, avg_monthly_rate, generated_at

    On failure: retries up to 3 times with exponential backoff (10s → 20s → 40s).
    After max_retries: writes to the Dead Letter Queue and re-raises.
    """
    task_id = self.request.id
    attempt = self.request.retries + 1
    started_at = time.monotonic()

    logger.info(
        "START | task_id=%s task=generate_supplier_report attempt=%d country=%s category=%s",
        task_id, attempt, country, category,
    )

    try:
        # --- Fetch data (worker reads from source, not from message payload) ---
        docs = suppliers_table.all()

        # Apply optional filters
        if country:
            docs = [d for d in docs if d.get("country") == country]
        if category:
            docs = [d for d in docs if category in d.get("categories", [])]

        # Simulate a heavier computation (e.g. external rate validation API call)
        # In production this would be real I/O; here we simulate 2 s of work.
        time.sleep(2)

        if not docs:
            result: dict[str, Any] = {
                "total": 0,
                "by_country": {},
                "by_category": {},
                "by_status": {},
                "avg_monthly_rate": None,
                "filters": {"country": country, "category": category},
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
            duration = time.monotonic() - started_at
            logger.info(
                "SUCCESS | task_id=%s attempt=%d duration=%.2fs total=0",
                task_id, attempt, duration,
            )
            return result

        # --- Aggregations ---
        by_country: dict[str, int] = {}
        by_category: dict[str, int] = {}
        by_status: dict[str, int] = {}
        total_rate = 0.0
        rate_count = 0

        for doc in docs:
            # By country
            c = doc.get("country", "unknown")
            by_country[c] = by_country.get(c, 0) + 1

            # By category (a supplier can have multiple)
            for cat in doc.get("categories", []):
                by_category[cat] = by_category.get(cat, 0) + 1

            # By status
            st = doc.get("status", "unknown")
            by_status[st] = by_status.get(st, 0) + 1

            # Average rate
            rate = doc.get("monthly_rate")
            if rate is not None:
                total_rate += float(rate)
                rate_count += 1

        avg_rate = round(total_rate / rate_count, 2) if rate_count else None

        result = {
            "total": len(docs),
            "by_country": by_country,
            "by_category": by_category,
            "by_status": by_status,
            "avg_monthly_rate": avg_rate,
            "filters": {"country": country, "category": category},
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

        duration = time.monotonic() - started_at
        logger.info(
            "SUCCESS | task_id=%s attempt=%d duration=%.2fs total=%d",
            task_id, attempt, duration, len(docs),
        )
        return result

    except MaxRetriesExceededError:
        # This is raised by self.retry() when max_retries is exhausted
        raise

    except Exception as exc:
        duration = time.monotonic() - started_at
        logger.error(
            "FAILURE | task_id=%s attempt=%d duration=%.2fs error=%s",
            task_id, attempt, duration, str(exc),
        )

        try:
            # Exponential backoff: 10s → 20s → 40s
            countdown = 10 * (2 ** self.request.retries)
            raise self.retry(exc=exc, countdown=countdown)
        except MaxRetriesExceededError:
            # All 3 retries exhausted — write to Dead Letter Queue
            _write_to_dlq(
                task_id=str(task_id),
                task_name="generate_supplier_report",
                attempt=attempt,
                error=str(exc),
            )
            raise
