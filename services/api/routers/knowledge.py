"""
routers/knowledge.py — HealthCore knowledge-base assistant (Milestone 7, RAG).

  POST /knowledge/query   { "question": "..." }  ->  { "answer": "..." }

No retrieval or generation logic lives here: the router only calls ``query()``
from data/pipelines/rag.py. The response schema has a single ``answer`` field,
so raw Qdrant hits, chunk texts and similarity scores can never reach the
client (they are only logged server-side by the pipeline at DEBUG level).
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from security import get_current_user

# ---------------------------------------------------------------------------
# Make the monorepo root importable so we can reuse data/pipelines/rag.py.
# Local: routers/ -> api/ -> services/ -> repo root.
# Docker: docker-compose mounts ./data and ./docs under /repo and sets REPO_ROOT.
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(os.getenv("REPO_ROOT") or Path(__file__).resolve().parents[3])
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from data.pipelines.rag import query  # noqa: E402

logger = logging.getLogger("uvicorn.error")

router = APIRouter(
    prefix="/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(get_current_user)],  # internal tool for patient coordinators
)


class KnowledgeQueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)


class KnowledgeQueryResponse(BaseModel):
    answer: str


@router.post("/query", response_model=KnowledgeQueryResponse)
async def knowledge_query(body: KnowledgeQueryRequest) -> KnowledgeQueryResponse:
    question = body.question.strip()
    if len(question) < 3:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Please write a question.")
    try:
        # query() makes blocking network calls (embeddings, Qdrant, LLM).
        answer = await run_in_threadpool(query, question)
    except Exception as exc:  # gateway/Qdrant down, missing key, quota...
        logger.error("knowledge query failed", exc_info=exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The knowledge assistant is not available right now. Please try again in a few minutes.",
        ) from exc
    return KnowledgeQueryResponse(answer=answer)
