"""
routers/agent.py — HealthCore coordinator agent (LangGraph, Part 1).

  POST /agent/query            { "question": "..." } -> { "answer": "...", "run_id": "..." }
  GET  /agent/runs             latest run traces            (admins only; ?status=, ?source=)
  GET  /agent/runs/{run_id}    one run's trace + checkpoints (admins only)

No business logic here: the router only invokes the compiled graph from
services/agent/graph.py, forwarding the caller's own bearer token so the
agent's tools read the incident/inventory services with that user's access
(the token is passed as runtime context: never stored in state, checkpoints
or traces). The graph is compiled when this module is imported
(API startup), so a structural error stops the API from starting instead of
failing on a request. It coexists with POST /knowledge/query (plain RAG).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from auth_models import Role
from security import get_current_user

# Local: routers/ -> api/ -> services/ -> repo root.  Docker: REPO_ROOT=/repo.
_REPO_ROOT = Path(os.getenv("REPO_ROOT") or Path(__file__).resolve().parents[3])
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.agent.graph import (  # noqa: E402
    AgentRunError,
    get_agent,
    get_trace_store,
    run_agent,
)

get_agent()  # compile at startup: structural errors surface here, not per request

router = APIRouter(prefix="/agent", tags=["agent"], dependencies=[Depends(get_current_user)])


class AgentQueryRequest(BaseModel):
    # No min_length on purpose: an empty question reaches the graph, which routes
    # it to reject_question (one of the graph's conditional edges).
    question: str = Field(default="", max_length=1000)


class AgentQueryResponse(BaseModel):
    answer: str
    run_id: str


def _require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user.get("role") != Role.ADMIN.value:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only admins can read agent traces.")
    return user


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


@router.post("/query", response_model=AgentQueryResponse)
async def agent_query(body: AgentQueryRequest, request: Request) -> AgentQueryResponse:
    try:
        result = await run_in_threadpool(run_agent, body.question, auth_token=_bearer(request))
    except AgentRunError as exc:
        # Full error + failed node are in the server log and in the run's trace.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The assistant couldn't answer right now. Please try again in a few minutes.",
            headers={"X-Agent-Run-Id": exc.run_id},
        ) from exc
    if result.status == "rejected":
        raise HTTPException(422, result.answer)
    return AgentQueryResponse(answer=result.answer, run_id=result.run_id)


@router.get("/runs", dependencies=[Depends(_require_admin)])
def list_runs(
    limit: int = Query(20, ge=1, le=200),
    status_filter: str | None = Query(None, alias="status"),
    source: str | None = Query(None, pattern="^(knowledge_base|incident_manager|inventory_manager)$"),
):
    return get_trace_store().list_runs(limit=limit, status=status_filter, source=source)


@router.get("/runs/{run_id}", dependencies=[Depends(_require_admin)])
def get_run(run_id: str):
    trace = get_trace_store().get(run_id)
    if trace is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found.")
    return trace
