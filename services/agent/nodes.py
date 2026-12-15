"""Graph nodes and routing conditions. One responsibility per node.

Nodes reuse existing code, they don't copy it:

- ``retrieve``          -> ``data.pipelines.rag.retrieve()``
- ``generate_answer``   -> ``data.pipelines.rag.generate_answer(question, context)``
  (live tool results are passed in as extra, clearly-labelled context blocks)
- ``lookup_ticket``     -> tools/incidents.py   (incident manager, read-only)
- ``lookup_inventory``  -> tools/inventory.py   (inventory manager, read-only)
- ``route_question``    -> router.py            (which sources this question needs)

``query()`` is not used anywhere in the graph: retrieval runs at most once per
run and every step shows up in the trace. Each node returns only the keys it
changes; LangGraph merges them into the state.
"""
from __future__ import annotations

import re

from langgraph.runtime import Runtime

from data.pipelines import rag

from .router import plan_route
from .state import AgentContext, AgentState
from .tools.contracts import (
    InventoryLookupInput,
    InventoryLookupOutput,
    TicketLookupInput,
    TicketLookupOutput,
)
from .tools.incidents import lookup_tickets
from .tools.inventory import lookup_inventory

MAX_QUESTION_CHARS = 1000

NO_CONTEXT_ANSWER = (
    "I don't have information about that in the HealthCore knowledge base. "
    "Please check with the clinic manager or the relevant team (for coverage "
    "questions, the billing team) before answering the patient."
)

# Node names (they are what shows up in traces and checkpoints).
RECEIVE = "receive_question"
REJECT = "reject_question"
ROUTE = "route_question"
LOOKUP_TICKET = "lookup_ticket"
LOOKUP_INVENTORY = "lookup_inventory"
RETRIEVE = "retrieve"
GENERATE = "generate_answer"
NO_CONTEXT = "no_context_answer"
TOOL_FALLBACK = "tool_fallback_answer"

# Which source each node reads (used by traces).
NODE_SOURCE = {LOOKUP_TICKET: "incident_manager", LOOKUP_INVENTORY: "inventory_manager",
               RETRIEVE: "knowledge_base"}


def _token(runtime: Runtime[AgentContext] | None) -> str | None:
    context = getattr(runtime, "context", None)
    return getattr(context, "auth_token", None)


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
    """Invalid input: explain the problem and stop. Nothing is looked up."""
    return {"answer": state.get("error") or "Please write a question."}


def route_question(state: AgentState) -> AgentState:
    """Decide which sources the question needs (knowledge base, tickets, stock)."""
    return {"plan": plan_route(state["question"]).model_dump(mode="json")}


def lookup_ticket(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Read the ticket(s) from the live incident manager (GET only, 4 s timeout)."""
    query = TicketLookupInput.model_validate(state["plan"]["ticket"])
    return {"ticket_result": lookup_tickets(query, auth_token=_token(runtime)).model_dump(mode="json")}


def lookup_stock(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Read stock from the live inventory manager (GET only, 4 s timeout)."""
    query = InventoryLookupInput.model_validate(state["plan"]["inventory"])
    return {"inventory_result": lookup_inventory(query, auth_token=_token(runtime)).model_dump(mode="json")}


def retrieve_context(state: AgentState) -> AgentState:
    """Search the knowledge base. Only chunks above min_score come back."""
    return {"context": rag.retrieve(state["question"])}


def generate_response(state: AgentState) -> AgentState:
    """Write the answer from what the earlier nodes found (no new lookups)."""
    blocks = live_blocks(state) + list(state.get("context") or [])
    return {"answer": rag.generate_answer(state["question"], blocks)}


def answer_no_context(state: AgentState) -> AgentState:
    """Nothing cleared the similarity threshold: say so instead of guessing."""
    return {"answer": NO_CONTEXT_ANSWER}


def tool_fallback_answer(state: AgentState) -> AgentState:
    """A live lookup failed and nothing else can answer: say what couldn't be confirmed."""
    return {"answer": fallback_message(state)}


# --------------------------------------------------------------------------- #
# Routing conditions (conditional edges)
# --------------------------------------------------------------------------- #
def route_after_receive(state: AgentState) -> str:
    return "invalid" if state.get("error") else "valid"


def next_step(state: AgentState) -> str:
    """After routing and after each source: run the next planned source, then answer.

    Order: incident manager -> inventory manager -> knowledge base -> answer node.
    """
    plan = state.get("plan") or {}
    if plan.get("ticket") and "ticket_result" not in state:
        return LOOKUP_TICKET
    if plan.get("inventory") and "inventory_result" not in state:
        return LOOKUP_INVENTORY
    if plan.get("use_knowledge_base") and "context" not in state:
        return RETRIEVE

    results = [r for r in (state.get("ticket_result"), state.get("inventory_result")) if r]
    usable = bool(state.get("context")) or any(r["status"] == "ok" for r in results)
    if usable:
        return GENERATE                      # partial failures are flagged inside the prompt
    if any(r["status"] != "ok" for r in results):
        return TOOL_FALLBACK                 # never invent a ticket status or a stock level
    return NO_CONTEXT


# --------------------------------------------------------------------------- #
# Live data -> prompt blocks / fallback text
# --------------------------------------------------------------------------- #
def _ticket_lines(t: dict) -> str:
    lines = [f"Ticket #{t['id']} — {t['title']}", f"Status: {t['status']}",
             f"Category: {t['category']}", f"Branch: {t['branch']}", f"Origin: {t['origin']}",
             f"Created: {t['created_at']}"]
    if t.get("updated_at"):
        lines.append(f"Last updated: {t['updated_at']}")
    return "\n".join(lines)


def live_blocks(state: AgentState) -> list[dict]:
    """Tool results as context blocks for generate_answer (titled 'LIVE · ...')."""
    blocks = []
    if raw := state.get("ticket_result"):
        out = TicketLookupOutput.model_validate(raw)
        title = "LIVE · Incident manager"
        if out.status == "ok" and re.search(r"/\d+$", out.request):  # one ticket by id
            text = _ticket_lines(raw["tickets"][0])
            section = f"Ticket #{out.tickets[0].id}"
        elif out.status == "ok":
            section = "Incident search"
            rows = [f"- #{t['id']} [{t['status']}] {t['category']} · {t['branch']} · "
                    f"{t['created_at'][:10]} — {t['title']}" for t in raw["tickets"]]
            text = (f"Matches: {out.total_matches} (showing {len(rows)}). Request: {out.request}\n"
                    + ("\n".join(rows) if rows else "No incidents match these filters."))
        else:
            section = "Lookup failed"
            text = f"COULD NOT CONFIRM: {fallback_ticket_text(out)}"
        blocks.append({"document_title": title, "section": section, "text": text,
                       "source_document": "incident-manager"})
    if raw := state.get("inventory_result"):
        out = InventoryLookupOutput.model_validate(raw)
        title = "LIVE · Inventory manager"
        if out.status == "ok":
            section = "Stock"
            rows = []
            for item in out.items:
                flag = " (BELOW MINIMUM)" if item.below_minimum else ""
                minimum = f"; minimum {item.min_stock}" if item.min_stock is not None else ""
                clinics = ", ".join(f"clinic {c}: {q}" for c, q in item.stock_by_clinic.items()) or "none"
                rows.append(f"- {item.name} ({item.sku}, {item.country}): current stock "
                            f"{item.current_stock} {item.unit}{minimum}{flag}. By clinic: {clinics}")
            text = "\n".join(rows)
        else:
            section = "Lookup failed"
            text = f"COULD NOT CONFIRM: {fallback_inventory_text(out)}"
        blocks.append({"document_title": title, "section": section, "text": text,
                       "source_document": "inventory-manager"})
    return blocks


def fallback_ticket_text(out: TicketLookupOutput) -> str:
    if out.status == "not_found":
        number = out.request.rsplit("/", 1)[-1]
        return f"I couldn't find ticket #{number} in the incident manager. Please double-check the number."
    return ("I couldn't confirm that ticket's status right now: the incident manager didn't respond. "
            "Please try again in a moment or check it on the Incidents page.")


def fallback_inventory_text(out: InventoryLookupOutput) -> str:
    if out.status == "not_found":
        return "I couldn't find that product in the inventory manager. Please check the product name or SKU."
    return ("I couldn't confirm the stock right now: the inventory manager didn't respond. "
            "Please check it on the Inventory page.")


def fallback_message(state: AgentState) -> str:
    parts = []
    if (raw := state.get("ticket_result")) and raw["status"] != "ok":
        parts.append(fallback_ticket_text(TicketLookupOutput.model_validate(raw)))
    if (raw := state.get("inventory_result")) and raw["status"] != "ok":
        parts.append(fallback_inventory_text(InventoryLookupOutput.model_validate(raw)))
    return " ".join(parts) or NO_CONTEXT_ANSWER
