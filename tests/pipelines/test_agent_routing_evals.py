"""Part 2 evals: RAG vs tool routing, fallback and live-data grounding.

They check traces recorded against the REAL services (incident manager and
inventory manager of services/api, seeded with scripts/seed_incidents.py and
seed_inventory.py) and the real 4Geeks models. Recorded with
``uv run python -m services.agent.record_eval_traces``; nothing is called here.

Run with the rest:  python -m pytest tests/pipelines/
"""
import json
import re
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "agent_eval_traces.json"
TRACES = {t["case_id"]: t for t in json.loads(FIXTURE.read_text(encoding="utf-8"))["traces"]}

POLICY_CASES = ["cancel_12h", "medicaid_georgia", "unlisted_insurer", "first_appointment",
                "referral_escalation"]
TOOLS = {"lookup_ticket", "lookup_inventory"}


def route(case_id: str) -> list[str]:
    return [s["node"] for s in TRACES[case_id]["steps"]]


def step(case_id: str, node: str) -> dict:
    return next(s["output"] for s in TRACES[case_id]["steps"] if s["node"] == node)


def tool_call(case_id: str) -> dict:
    node = "lookup_ticket" if "lookup_ticket" in route(case_id) else "lookup_inventory"
    return step(case_id, node)["tool_call"]


# --------------------------------------------------------------------------- #
# Routing: tool, not RAG
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("case_id", ["ticket_status", "ticket_search"])
def test_ticket_questions_use_the_incident_tool_not_the_rag(case_id):
    assert TRACES[case_id]["sources_used"] == "incident_manager"
    assert "retrieve" not in route(case_id)
    assert tool_call(case_id)["request"].startswith("GET /api/incidents")
    assert step(case_id, "route_question")["plan"]["use_knowledge_base"] is False


@pytest.mark.parametrize("case_id", ["inventory_stock", "inventory_out_of_stock"])
def test_stock_questions_use_the_inventory_tool_not_the_rag(case_id):
    assert TRACES[case_id]["sources_used"] == "inventory_manager"
    assert "retrieve" not in route(case_id)
    assert tool_call(case_id)["request"] == "GET /inventory/products"


# --------------------------------------------------------------------------- #
# Routing: RAG, not a tool
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("case_id", POLICY_CASES)
def test_policy_questions_use_the_rag_not_a_tool(case_id):
    assert TRACES[case_id]["sources_used"] == "knowledge_base"
    assert not TOOLS & set(route(case_id))
    plan = step(case_id, "route_question")["plan"]
    assert plan["ticket"] is None and plan["inventory"] is None


# --------------------------------------------------------------------------- #
# Routing: both, in order
# --------------------------------------------------------------------------- #
def test_mixed_question_uses_the_tool_then_the_rag():
    assert TRACES["ticket_and_policy"]["sources_used"] == "incident_manager > knowledge_base"
    assert route("ticket_and_policy") == [
        "receive_question", "route_question", "lookup_ticket", "retrieve", "generate_answer"]
    answer = TRACES["ticket_and_policy"]["answer"]
    live_status = tool_call("ticket_and_policy")["tickets"][0]["status"]
    assert live_status in answer                    # ticket part from the live system
    assert re.search(r"\bnot\b.*Georgia|Georgia.*\bnot\b", answer, re.S)  # policy part from the RAG


def test_router_was_the_model_and_needed_no_hint_from_the_user():
    for case_id, trace in TRACES.items():
        if "route_question" in route(case_id):
            assert step(case_id, "route_question")["plan"]["router"] == "llm", case_id
            assert not re.search(r"\b(rag|tool|knowledge base|incident manager)\b",
                                 trace["question"], re.I)


# --------------------------------------------------------------------------- #
# Fallback: no made-up status
# --------------------------------------------------------------------------- #
def test_incident_service_down_gives_an_honest_fallback():
    trace = TRACES["ticket_service_down"]
    call = tool_call("ticket_service_down")
    assert call["status"] in {"error", "timeout"}
    assert trace["status"] == "tool_fallback"
    assert route("ticket_service_down")[-1] == "tool_fallback_answer"
    assert "generate_answer" not in route("ticket_service_down")   # no model to invent a status
    assert trace["answer"].startswith("I couldn't confirm that ticket's status right now")
    assert not re.search(r"\b(open|in_progress|resolved|discarded)\b", trace["answer"])


def test_missing_ticket_is_reported_not_invented():
    trace = TRACES["ticket_not_found"]
    assert tool_call("ticket_not_found")["status"] == "not_found"
    assert trace["status"] == "tool_fallback"
    assert "couldn't find ticket #99999" in trace["answer"]


# --------------------------------------------------------------------------- #
# Grounding on live data: the answer repeats what the service returned
# --------------------------------------------------------------------------- #
def test_ticket_answer_matches_the_live_status():
    call = tool_call("ticket_status")
    assert call["status"] == "ok" and call["tickets"][0]["id"] == 2
    assert call["tickets"][0]["status"] in TRACES["ticket_status"]["answer"]


def test_ticket_search_answer_matches_the_live_count():
    call = tool_call("ticket_search")
    assert re.search(rf"\b{call['total_matches']}\b", TRACES["ticket_search"]["answer"])


@pytest.mark.parametrize("case_id", ["inventory_stock", "inventory_out_of_stock"])
def test_stock_answer_matches_the_live_quantity(case_id):
    item = tool_call(case_id)["items"][0]
    assert re.search(rf"\b{item['current_stock']}\b", TRACES[case_id]["answer"])


def test_tool_calls_were_fast_and_bounded():
    for case_id, trace in TRACES.items():
        if TOOLS & set(route(case_id)):
            assert tool_call(case_id)["latency_ms"] < 4000, case_id  # under the 4 s timeout
