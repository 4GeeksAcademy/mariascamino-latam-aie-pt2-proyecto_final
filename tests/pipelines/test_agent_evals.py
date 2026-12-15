"""Agent evals on traces recorded from real runs (4Geeks models + Qdrant).

The traces in fixtures/agent_eval_traces.json were produced by
``uv run python -m services.agent.record_eval_traces``. These evals check them
without calling the models again: trace evals (which nodes ran, in what order,
what retrieve found) and grounding evals (the answer keeps the
healthcore-BRIEFING facts and rules). They are an addition to the RAG tests
in test_rag.py, not a replacement.

Run everything with one command:  python -m pytest tests/pipelines/
"""
import json
import re
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "agent_eval_traces.json"
TRACES = {t["case_id"]: t for t in json.loads(FIXTURE.read_text(encoding="utf-8"))["traces"]}

# Part 1 policy questions (knowledge base only); Part 2 cases live in test_agent_routing_evals.py.
PART1 = ["cancel_12h", "medicaid_georgia", "unlisted_insurer", "first_appointment",
         "referral_escalation", "off_topic", "empty_question"]
ANSWERED = [cid for cid in PART1 if TRACES[cid]["status"] == "answered"]


def nodes(case_id: str) -> list[str]:
    return [step["node"] for step in TRACES[case_id]["steps"]]


def retrieved(case_id: str) -> list[dict]:
    [step] = [s for s in TRACES[case_id]["steps"] if s["node"] == "retrieve"]
    return step["output"]["retrieved"]


# --------------------------------------------------------------------------- #
# Trace evals: routing and order
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("case_id", ANSWERED)
def test_retrieve_runs_once_and_before_generation(case_id):
    route = nodes(case_id)
    assert route == ["receive_question", "route_question", "retrieve", "generate_answer"]
    assert route.count("retrieve") == 1  # query() is never re-wrapped in a node
    assert TRACES[case_id]["sources_used"] == "knowledge_base"


def test_off_topic_question_routes_to_no_context_and_skips_generation():
    trace = TRACES["off_topic"]
    assert trace["status"] == "no_context"
    assert nodes("off_topic") == ["receive_question", "route_question", "retrieve", "no_context_answer"]
    assert retrieved("off_topic") == []  # nothing cleared min_score
    assert "don't have information" in trace["answer"]


def test_empty_question_is_rejected_before_any_retrieval():
    assert nodes("empty_question") == ["receive_question", "reject_question"]
    assert TRACES["empty_question"]["answer"] == "Please write a question."


@pytest.mark.parametrize("case_id", list(TRACES))  # all recorded runs, Part 1 and Part 2
def test_every_run_left_checkpoints_and_finished(case_id):
    trace = TRACES[case_id]
    checkpoints = trace["checkpoints"]
    assert len(checkpoints) == len(trace["steps"]) + 2  # input + one per node + start
    assert checkpoints[-1]["next"] == []  # the run reached END
    assert trace["error"] in (None, "Please write a question.")


@pytest.mark.parametrize("case_id, source_document, section_start", [
    ("cancel_12h", "appointment-policy", "Cancellation policy"),
    ("medicaid_georgia", "insurance-coverage", "United States"),
    ("unlisted_insurer", "insurance-coverage", "No coordinator should confirm"),
    ("first_appointment", "new-patient-checklist", None),
    ("referral_escalation", "referral-process", "If a patient hasn't received"),
])
def test_retrieve_found_the_right_policy(case_id, source_document, section_start):
    top3 = retrieved(case_id)[:3]
    assert any(
        hit["source_document"] == source_document
        and (section_start is None or hit["section"].startswith(section_start))
        for hit in top3
    ), top3
    assert all(hit["score"] >= 0.30 for hit in retrieved(case_id))  # threshold applied


# --------------------------------------------------------------------------- #
# Grounding evals: answers keep the BRIEFING facts and rules
# --------------------------------------------------------------------------- #
def test_cancellation_answer_keeps_exact_fees_and_medicare_exception():
    answer = TRACES["cancel_12h"]["answer"]
    assert "50 USD" in answer and "40 GBP" in answer
    assert re.search(r"Medicare (and|or) Medicaid patients (are|will) not (be )?charged", answer)


def test_medicaid_is_not_confirmed_for_georgia():
    answer = TRACES["medicaid_georgia"]["answer"]
    assert "Georgia" in answer
    assert re.search(r"\bnot\b", answer)
    assert "Texas" in answer or "Florida" in answer


def test_unlisted_insurer_is_sent_to_billing_not_confirmed():
    answer = TRACES["unlisted_insurer"]["answer"]
    assert "Tom Callahan" in answer
    assert not re.search(r"\b(is|are) (covered|accepted)\b", answer, re.I)


def test_first_appointment_lists_documents_from_the_checklist():
    answer = TRACES["first_appointment"]["answer"].lower()
    assert "id" in answer and "insurance card" in answer and "medications" in answer


def test_referral_escalation_names_the_right_person():
    answer = TRACES["referral_escalation"]["answer"]
    assert "Marcus Reid" in answer


@pytest.mark.parametrize("case_id", ANSWERED)
def test_answers_cite_their_source(case_id):
    assert "Source:" in TRACES[case_id]["answer"]
