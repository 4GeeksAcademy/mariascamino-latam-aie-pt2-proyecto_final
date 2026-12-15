"""Graph nodes and routing conditions. One responsibility per node.

Nodes reuse the RAG functions from data/pipelines/rag.py, they don't copy them:

- ``retrieve``         -> ``data.pipelines.rag.retrieve()`` (embed + Qdrant + min_score)
- ``generate_answer``  -> ``data.pipelines.rag.generate_answer(question, context)``
  with the context the ``retrieve`` node already produced. ``query()``
  (retrieve + generate in one call) is NOT used anywhere in the graph, so
  retrieval runs exactly once per run and every step shows up in the trace.

Each node returns only the keys it changes; LangGraph merges them into the state.
"""
from __future__ import annotations

from data.pipelines import rag

from .state import AgentState

MAX_QUESTION_CHARS = 1000

NO_CONTEXT_ANSWER = (
    "I don't have information about that in the HealthCore knowledge base. "
    "Please check with the clinic manager or the relevant team (for coverage "
    "questions, the billing team) before answering the patient."
)


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #
def receive_question(state: AgentState) -> AgentState:
    """Entry node: normalise and validate the question. No model calls."""
    question = " ".join((state.get("question") or "").split())
    if len(question) < 3:
        return {"question": question, "error": "Please write a question."}
    if len(question) > MAX_QUESTION_CHARS:
        return {"question": question[:MAX_QUESTION_CHARS],
                "error": f"The question is too long (max {MAX_QUESTION_CHARS} characters)."}
    return {"question": question, "error": None}


def reject_question(state: AgentState) -> AgentState:
    """Invalid input: explain the problem and stop. Nothing is retrieved."""
    return {"answer": state.get("error") or "Please write a question."}


def retrieve_context(state: AgentState) -> AgentState:
    """Search the knowledge base. Only chunks above min_score come back."""
    return {"context": rag.retrieve(state["question"])}


def generate_response(state: AgentState) -> AgentState:
    """Write the answer from the context already retrieved (no second search)."""
    return {"answer": rag.generate_answer(state["question"], state["context"])}


def answer_no_context(state: AgentState) -> AgentState:
    """Nothing cleared the similarity threshold: say so instead of guessing."""
    return {"answer": NO_CONTEXT_ANSWER}


# --------------------------------------------------------------------------- #
# Routing conditions (conditional edges)
# --------------------------------------------------------------------------- #
def route_after_receive(state: AgentState) -> str:
    return "invalid" if state.get("error") else "valid"


def route_after_retrieve(state: AgentState) -> str:
    return "has_context" if state.get("context") else "no_context"
