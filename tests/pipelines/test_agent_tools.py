"""Unit tests for Part 2: tools, router and tool routing in the graph (offline).

HTTP is replaced by an httpx.MockTransport that answers like the real
incident/inventory endpoints; the router model is replaced by fixed plans.
"""
import json
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

import data.pipelines.rag as rag
from services.agent import graph as G
from services.agent import nodes, router
from services.agent.router import RoutePlan
from services.agent.tools import http
from services.agent.tools.contracts import InventoryLookupInput, TicketLookupInput
from services.agent.tools.incidents import lookup_tickets
from services.agent.tools.inventory import lookup_inventory
from services.agent.tracing import TraceStore

TICKET_12 = {"id": 12, "title": "Card reader double-charged a copay", "description": "...",
             "category": "billing_error", "status": "in_progress", "origin": "customer",
             "branch": "miami_brickell", "created_at": "2026-11-02T14:00:00Z",
             "updated_at": "2026-11-03T09:30:00Z"}
GLOVES = {"id": 1, "name": "Nitrile gloves (box of 100)", "sku": "HCR-PPE-001", "category": "ppe",
          "unit": "box", "country": "US", "current_stock": 620, "expiry_date": None,
          "min_stock": 200, "stock_by_clinic": {"1": 400, "4": 220}}
MASKS = {"id": 2, "name": "Surgical mask (pack of 50)", "sku": "HCR-PPE-002", "category": "ppe",
         "unit": "pack", "country": "UK", "current_stock": 40, "expiry_date": None,
         "min_stock": 100, "stock_by_clinic": {"10": 40}}


class FakeAPI:
    """Answers like services/api for the GET endpoints the tools use."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if self.mode == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if self.mode == "500":
            return httpx.Response(500, json={"detail": "boom"})
        path = request.url.path
        if path == "/api/incidents/12":
            return httpx.Response(200, json=TICKET_12)
        if path.startswith("/api/incidents/"):
            return httpx.Response(404, json={"detail": "Incident not found."})
        if path == "/api/incidents":
            rows = [TICKET_12] if request.url.params.get("status") in (None, "in_progress") else []
            return httpx.Response(200, json=rows)
        if path == "/inventory/products":
            if "authorization" not in request.headers:
                return httpx.Response(401, json={"detail": "Not authenticated"})
            return httpx.Response(200, json=[GLOVES, MASKS])
        return httpx.Response(404, json={})


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    monkeypatch.setattr(http, "_transport", httpx.MockTransport(fake))
    return fake


# --------------------------------------------------------------------------- #
# Tool contracts and behaviour
# --------------------------------------------------------------------------- #
def test_ticket_by_id_reads_the_incident_endpoint(api):
    out = lookup_tickets(TicketLookupInput(ticket_id=12), auth_token="jwt")

    assert out.status == "ok"
    assert out.request == "GET /api/incidents/12"
    assert out.tickets[0].status == "in_progress"
    assert api.requests[0].headers["authorization"] == "Bearer jwt"


def test_ticket_search_uses_the_list_filters(api):
    out = lookup_tickets(TicketLookupInput(status="in_progress", branch="miami_brickell"))

    assert out.status == "ok" and out.total_matches == 1
    assert dict(api.requests[0].url.params) == {"status": "in_progress", "branch": "miami_brickell"}


def test_missing_ticket_is_not_found(api):
    out = lookup_tickets(TicketLookupInput(ticket_id=999))
    assert out.status == "not_found" and out.tickets == []


@pytest.mark.parametrize("mode, status", [("timeout", "timeout"), ("down", "error"), ("500", "error")])
def test_ticket_tool_failures_never_raise(api, mode, status):
    api.mode = mode
    out = lookup_tickets(TicketLookupInput(ticket_id=12))
    assert out.status == status and out.tickets == []


def test_ticket_input_needs_an_id_or_a_filter():
    with pytest.raises(ValueError):
        TicketLookupInput()


def test_inventory_finds_matching_products_with_live_stock(api):
    out = lookup_inventory(InventoryLookupInput(product_query="nitrile gloves"), auth_token="jwt")

    assert out.status == "ok"
    assert [i.sku for i in out.items] == ["HCR-PPE-001"]
    assert out.items[0].current_stock == 620


def test_inventory_unknown_product_is_not_found(api):
    out = lookup_inventory(InventoryLookupInput(product_query="defibrillator pads"), auth_token="jwt")
    assert out.status == "not_found"


def test_inventory_without_credentials_does_not_call_the_service(api):
    out = lookup_inventory(InventoryLookupInput(product_query="gloves"), auth_token=None)
    assert out.status == "error" and api.requests == []


def test_timeout_is_an_explicit_number():
    assert isinstance(http.TOOL_TIMEOUT_SECONDS, float) and 3 <= http.TOOL_TIMEOUT_SECONDS <= 5


def test_tools_are_read_only(api):
    lookup_tickets(TicketLookupInput(ticket_id=12))
    lookup_tickets(TicketLookupInput(status="open"))
    lookup_inventory(InventoryLookupInput(product_query="gloves"), auth_token="jwt")
    assert {r.method for r in api.requests} == {"GET"}
    tools_dir = Path(http.__file__).parent
    source = "".join(p.read_text() for p in tools_dir.glob("*.py"))
    for verb in (".post(", ".put(", ".patch(", ".delete(", "method="):
        assert verb not in source


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def test_router_parses_the_model_plan_and_drops_invalid_filters(monkeypatch):
    monkeypatch.setattr(router, "_ask_model", lambda q: json.dumps({
        "use_knowledge_base": False,
        "ticket": {"ticket_id": None, "status": "OPEN", "branch": "narnia", "category": "billing_error"},
        "inventory": None, "reason": "current incidents"}))

    plan = router.plan_route("Open billing incidents in Narnia?")

    assert plan.router == "llm"
    assert plan.ticket.status == "open" and plan.ticket.category == "billing_error"
    assert plan.ticket.branch is None  # not a real branch -> dropped
    assert plan.sources() == ["incident_manager"]


def test_router_falls_back_to_rules_when_the_model_fails(monkeypatch):
    def broken(question):
        raise TimeoutError("gateway")

    monkeypatch.setattr(router, "_ask_model", broken)

    plan = router.plan_route("What's the status of ticket 482?")

    assert plan.router == "rules"
    assert plan.ticket.ticket_id == 482
    assert not plan.use_knowledge_base


@pytest.mark.parametrize("question, sources", [
    ("What's the status of ticket #482?", ["incident_manager"]),
    ("Do we have stock of nitrile gloves?", ["inventory_manager"]),
    ("Is there a charge for cancelling 12 hours in advance?", ["knowledge_base"]),
    ("Incident 12 is about a no-show fee: what's its status and what's the policy?",
     ["incident_manager", "knowledge_base"]),
])
def test_rules_router(question, sources):
    assert router.rules_plan(question).sources() == sources


def test_garbage_model_output_never_leaves_a_plan_without_sources(monkeypatch):
    monkeypatch.setattr(router, "_ask_model", lambda q: '{"use_knowledge_base": false}')
    assert router.plan_route("hello there").sources() == ["knowledge_base"]


# --------------------------------------------------------------------------- #
# Graph routing with tools
# --------------------------------------------------------------------------- #
CHUNK = {"source_document": "appointment-policy", "document_title": "Appointment and Cancellation Policy",
         "section": "Cancellation policy", "chunk_index": 1, "text": "50 USD", "score": 0.6}


@pytest.fixture
def run(api, monkeypatch):
    seen = {"retrieve": 0, "generate": []}

    def retrieve(question, **kwargs):
        seen["retrieve"] += 1
        return [CHUNK]

    def generate_answer(question, blocks):
        seen["generate"].append(blocks)
        return "generated"

    monkeypatch.setattr(rag, "retrieve", retrieve)
    monkeypatch.setattr(rag, "generate_answer", generate_answer)
    agent, store = G.build_graph(InMemorySaver()), TraceStore()

    def _run(plan: RoutePlan, question="A coordinator question?"):
        monkeypatch.setattr(nodes, "plan_route", lambda q: plan)
        result = G.run_agent(question, agent=agent, store=store, auth_token="jwt")
        return result, store.get(result.run_id), seen

    return _run


def test_ticket_question_uses_the_tool_not_the_rag(run):
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=12)))

    assert trace["route"] == "receive_question > route_question > lookup_ticket > generate_answer"
    assert trace["sources_used"] == "incident_manager"
    assert seen["retrieve"] == 0
    [blocks] = seen["generate"]
    assert blocks[0]["document_title"] == "LIVE · Incident manager"
    assert "Status: in_progress" in blocks[0]["text"]


def test_policy_question_uses_the_rag_not_a_tool(run, api):
    result, trace, seen = run(RoutePlan(use_knowledge_base=True))

    assert trace["sources_used"] == "knowledge_base"
    assert api.requests == []  # no live service was called


def test_mixed_question_uses_tool_then_rag(run):
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=12), use_knowledge_base=True))

    assert trace["sources_used"] == "incident_manager > knowledge_base"
    [blocks] = seen["generate"]
    assert [b["document_title"] for b in blocks] == ["LIVE · Incident manager", CHUNK["document_title"]]


def test_stock_question_uses_the_inventory_tool(run):
    result, trace, seen = run(RoutePlan(inventory=InventoryLookupInput(product_query="surgical masks")))

    assert trace["sources_used"] == "inventory_manager"
    [blocks] = seen["generate"]
    assert "current stock 40 pack; minimum 100 (BELOW MINIMUM)" in blocks[0]["text"]


@pytest.mark.parametrize("mode", ["timeout", "down"])
def test_service_down_goes_to_fallback_without_inventing(run, api, mode):
    api.mode = mode
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=12)))

    assert result.status == "tool_fallback"
    assert trace["route"].endswith("lookup_ticket > tool_fallback_answer")
    assert result.answer.startswith("I couldn't confirm that ticket's status right now")
    assert seen["generate"] == []  # the model never sees a missing status to fill in


def test_unknown_ticket_goes_to_fallback(run):
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=999)))

    assert result.status == "tool_fallback"
    assert "couldn't find ticket #999" in result.answer


def test_tool_failure_with_rag_context_still_flags_the_unconfirmed_part(run, api):
    api.mode = "timeout"
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=12), use_knowledge_base=True))

    assert result.status == "answered"
    [blocks] = seen["generate"]
    assert blocks[0]["text"].startswith("COULD NOT CONFIRM")


def test_trace_records_the_tool_call(run):
    result, trace, seen = run(RoutePlan(ticket=TicketLookupInput(ticket_id=12)))

    tool_step = next(s for s in trace["steps"] if s["node"] == "lookup_ticket")
    call = tool_step["output"]["tool_call"]
    assert call["tool"] == "incident_lookup"
    assert call["request"] == "GET /api/incidents/12"
    assert call["status"] == "ok"
    assert call["tickets"][0]["status"] == "in_progress"
    route_step = next(s for s in trace["steps"] if s["node"] == "route_question")
    assert route_step["output"]["plan"]["ticket"]["ticket_id"] == 12
