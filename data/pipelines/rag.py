"""HealthCore knowledge base — retrieval and generation (Milestone 7).

Public functions:

- ``retrieve(query, k=5, min_score=...)``  -> list of payload dicts above the threshold
- ``generate_answer(question, context)``    -> model-written answer from those payloads
- ``query(question)``                       -> ``generate_answer(question, retrieve(question))``

``query()`` is the only function external consumers (the API) should call.
``retrieve()`` and ``generate_answer()`` stay separate so the LangGraph agent
of the next project can run them as two different nodes.

The client NEVER receives raw Qdrant hits: every answer goes through the
generation model, even when nothing was retrieved.
"""

from __future__ import annotations

import logging
import os

from data.process.rag import COLLECTION_NAME, embed, get_llm_client, get_qdrant_client

logger = logging.getLogger(__name__)

GENERATION_MODEL = os.getenv("GENERATION_MODEL", "online/openrouter/openai/gpt-6-luna")

# Cosine-similarity floor. Calibrated with data/eval/run_eval.py against the
# 4Geeks embeddings model (see docs/rag/rag-design.md, "Similarity threshold").
DEFAULT_MIN_SCORE = float(os.getenv("RAG_MIN_SCORE", "0.30"))
DEFAULT_K = int(os.getenv("RAG_TOP_K", "5"))

NO_CONTEXT_MARKER = "NO RELEVANT CONTEXT WAS FOUND IN THE KNOWLEDGE BASE."

SYSTEM_PROMPT = """\
You are HealthCore's best patient-service representative, helping a patient \
coordinator who is at the front desk or on the phone with a patient. HealthCore \
runs 12 clinics: Texas, Florida and Georgia in the United States, and London and \
Manchester in the United Kingdom.

Voice: clear, warm and empathetic, like the clinic's best service salesperson. \
Go straight to what the coordinator can tell the patient. Short paragraphs or a \
few bullets; no filler.

Rules you must always follow:
1. Use ONLY the facts in the CONTEXT block. Never use outside knowledge about \
HealthCore, insurers, fees or timeframes.
2. Copy every fee, percentage, insurer name, timeframe and number exactly as it \
appears in the context. Never round, convert currencies or estimate.
3. Insurance: if the question does not say the country, answer separately for \
the United States and for the United Kingdom. If the insurer or plan asked \
about is not explicitly listed in the context, do NOT confirm or deny coverage: \
say it must be verified with the billing team (Tom Callahan) first.
4. No-show / late-cancellation fees never apply to Medicare or Medicaid \
patients. Never say or imply that they will be charged, and whenever you \
mention one of those fees, also state that Medicare and Medicaid patients are \
not charged it.
5. If the context does not contain the answer (or says """ + f'"{NO_CONTEXT_MARKER}"' + """), \
say plainly that the knowledge base doesn't have that information and suggest \
checking with the clinic manager or the relevant team. Do not guess.
6. Never ask for, repeat or invent patient personal data (names, diagnoses, \
record numbers). Talk about policies and procedures only.
7. Answer in the same language as the question.
8. End with one line "Source:" listing the document and section titles you \
used, exactly as given in the context headers. Omit it if you used none.
9. Context blocks titled "LIVE · ..." come from HealthCore's live systems \
(incident manager, inventory manager) at the moment of the question. Report \
their values exactly (ticket status, dates, stock numbers). If a LIVE block \
says "COULD NOT CONFIRM", tell the coordinator you couldn't confirm that part \
right now and never guess a status or a quantity. Policies come only from the \
knowledge-base blocks, live data only from the LIVE blocks."""


# --------------------------------------------------------------------------- #
# retrieve()
# --------------------------------------------------------------------------- #
def _search(vector: list[float], k: int):
    """Raw Qdrant nearest-neighbour search (kept apart so tests can mock it)."""
    response = get_qdrant_client().query_points(
        collection_name=COLLECTION_NAME,
        query=vector,
        limit=k,
        with_payload=True,
    )
    return response.points


def retrieve(query: str, *, k: int = DEFAULT_K, min_score: float = DEFAULT_MIN_SCORE) -> list[dict]:
    """Embed ``query``, get the top-k chunks and drop any hit below ``min_score``.

    Returns plain payload dicts (``source_document``, ``section``, ``text``, ...)
    plus the hit's ``score``, best first. It can return fewer than ``k``
    results, or none, when nothing is similar enough.
    """
    if not query or not query.strip():
        return []
    hits = _search(embed(query), k)
    results = [
        {**(hit.payload or {}), "score": float(hit.score)}
        for hit in hits
        if hit.score >= min_score
    ]
    logger.debug(
        "retrieve(%r): %d/%d hits >= %.2f %s",
        query, len(results), len(hits), min_score,
        [(r.get("source_document"), r.get("chunk_index"), round(r["score"], 3)) for r in results],
    )
    return results


# --------------------------------------------------------------------------- #
# generate_answer()
# --------------------------------------------------------------------------- #
def build_context(context: list[dict]) -> str:
    """Format retrieved payloads as labelled blocks for the prompt."""
    if not context:
        return NO_CONTEXT_MARKER
    blocks = []
    for i, chunk in enumerate(context, start=1):
        title = chunk.get("document_title") or chunk.get("source_document", "unknown")
        header = f"[{i}] {title} > {chunk.get('section', '')}"
        blocks.append(f"{header}\n{chunk.get('text', '').strip()}")
    return "\n\n".join(blocks)


def build_messages(question: str, context: list[dict]) -> list[dict]:
    user = (
        "CONTEXT (HealthCore knowledge base):\n"
        "---\n"
        f"{build_context(context)}\n"
        "---\n\n"
        f"Coordinator's question: {question.strip()}"
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def _complete(messages: list[dict]) -> str:
    """Call the generation (chat) model — never the embeddings model."""
    response = get_llm_client().chat.completions.create(
        model=GENERATION_MODEL,
        messages=messages,
        temperature=0.1,
    )
    return (response.choices[0].message.content or "").strip()


def generate_answer(question: str, context: list[dict]) -> str:
    """Prompt assembly + generation LLM call. Always returns model output."""
    answer = _complete(build_messages(question, context))
    if not answer:
        raise RuntimeError("The generation model returned an empty answer.")
    return answer


# --------------------------------------------------------------------------- #
# query()
# --------------------------------------------------------------------------- #
def query(question: str) -> str:
    """Answer a coordinator's question from the HealthCore knowledge base."""
    if not question or not question.strip():
        raise ValueError("The question cannot be empty.")
    return generate_answer(question, retrieve(question))
