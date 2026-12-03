"""
routes/tasks.py — Task status endpoint.

GET /tasks/{task_id}
    Queries Redis (via Celery's result backend) for the current state of a task.
    Returns status and result when available.

Celery states exposed:
    pending  — task is queued, not yet picked up by a worker
    started  — worker has picked it up and is processing it
    success  — task completed successfully; result is available
    failure  — task failed (all retries exhausted or unretried error)
    retry    — task is waiting for its next retry attempt
"""
from __future__ import annotations

from typing import Any

from celery.result import AsyncResult
from fastapi import APIRouter

from celery_app import app as celery_app

router = APIRouter(prefix="/tasks", tags=["tasks"])

# Map Celery's internal state names to the API contract states
_STATE_MAP = {
    "PENDING": "pending",
    "RECEIVED": "pending",
    "STARTED": "started",
    "RETRY": "retry",
    "SUCCESS": "success",
    "FAILURE": "failure",
    "REVOKED": "failure",
}


@router.get("/{task_id}")
def get_task_status(task_id: str) -> dict[str, Any]:
    """
    Return the current status of an async task.

    Response shape:
        {
            "task_id":  "...",
            "status":   "pending" | "started" | "retry" | "success" | "failure",
            "result":   <any> | null,   # populated on success
            "error":    "..."  | null,  # populated on failure
        }
    """
    result: AsyncResult = AsyncResult(task_id, app=celery_app)
    state = _STATE_MAP.get(result.state, result.state.lower())

    payload: dict[str, Any] = {
        "task_id": task_id,
        "status": state,
        "result": None,
        "error": None,
    }

    if result.state == "SUCCESS":
        payload["result"] = result.result

    elif result.state == "FAILURE":
        # result.result holds the exception instance on failure
        payload["error"] = str(result.result)

    elif result.state == "RETRY":
        # result.result holds the exception that triggered the retry
        payload["error"] = str(result.result)

    return payload
