"""
services/api/celery_app.py — Celery application instance for HealthCore.

Broker:         Redis  (REDIS_URL env var, default redis://localhost:6379/0)
Result backend: Redis  (same instance — task states are stored in Redis)

Worker startup (from services/api/ directory):
    celery -A celery_app worker --loglevel=info

Flower monitoring (requires docker compose up -d flower, or separately):
    celery -A celery_app flower --port=5555

Tasks are discovered automatically from the `tasks` package.
"""
from __future__ import annotations

import os

from celery import Celery
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).parent / ".env")

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

app = Celery(
    "healthcore",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=["tasks.supplier_tasks"],
)

app.conf.update(
    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Timezone
    timezone="UTC",
    enable_utc=True,
    # Task behaviour
    task_track_started=True,          # exposes STARTED state (not just PENDING/SUCCESS/FAILURE)
    task_acks_late=True,              # ACK only after the task finishes (not before)
    worker_prefetch_multiplier=1,     # one task at a time per worker process
    # Result expiry — keep results in Redis for 24 h
    result_expires=86_400,
    # Timeouts — a task that never finishes blocks the pool
    task_soft_time_limit=120,         # raises SoftTimeLimitExceeded after 2 min
    task_time_limit=180,              # SIGKILL after 3 min
)
