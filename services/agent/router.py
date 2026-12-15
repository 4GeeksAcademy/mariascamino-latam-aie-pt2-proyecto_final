"""Routing: decide from the question alone which source(s) the agent needs.

Sources:
- knowledge_base     stable policies/procedures (RAG over healthcore_knowledge)
- incident_manager   live support tickets      (tool: incident_lookup)
- inventory_manager  live medical-supply stock  (tool: inventory_lookup)

``plan_route()`` asks the generation model for a small JSON plan (the user never
names the source). The plan is validated against the tool contracts; invalid
filter values are dropped. If the model fails or returns something unusable,
deterministic rules take over, so routing never breaks a run. The plan says
which way it was made (``router: llm | rules``) and the trace shows it.
"""
from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ValidationError

from .tools.contracts import InventoryLookupInput, TicketLookupInput

logger = logging.getLogger(__name__)

# Allowed incident filter values come from the same shared rules the incident API uses.
_SHARED = Path(__file__).resolve().parents[2] / "packages" / "shared"
if _SHARED.exists() and str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))
try:
    import incident_rules  # type: ignore

    ALLOWED = {
        "status": list(incident_rules.STATUSES),
        "category": list(incident_rules.CATEGORIES),
        "branch": list(incident_rules.BRANCHES),
        "origin": list(incident_rules.ORIGINS),
    }
except ImportError:  # pragma: no cover - shared package not mounted
    ALLOWED = {}


class RoutePlan(BaseModel):
    use_knowledge_base: bool = False
    ticket: Optional[TicketLookupInput] = None
    inventory: Optional[InventoryLookupInput] = None
    router: Literal["llm", "rules"] = "llm"
    reason: str = ""

    def sources(self) -> list[str]:
        """Planned sources in the order the graph runs them (tools first, then RAG)."""
        out = []
        if self.ticket:
            out.append("incident_manager")
        if self.inventory:
            out.append("inventory_manager")
        if self.use_knowledge_base:
            out.append("knowledge_base")
        return out


ROUTER_PROMPT = """\
You route questions from HealthCore patient coordinators to the right data source.
Reply with ONE JSON object and nothing else.

Sources:
- "knowledge_base": stable policies and procedures — insurance coverage, appointment and \
cancellation policy, fees, reminders, internal referral process, new-patient checklist.
- "incident_manager": LIVE support tickets/incidents (status, category, branch, dates). Use it \
when the question is about a specific ticket/incident/case number or about current incidents \
(e.g. "open billing incidents in Miami Brickell").
- "inventory_manager": LIVE stock of medical supplies (gloves, masks, test kits, saline…). \
Use it for "do we have / how much stock of X".

A question can need more than one source (e.g. a ticket's status AND the policy it is about).
Never use the knowledge base for a ticket's status or for stock levels: those only live in the \
live systems.

JSON schema:
{{"use_knowledge_base": true|false,
  "ticket": null | {{"ticket_id": <int or null>, "status": <str or null>, "category": <str or null>, \
"branch": <str or null>, "origin": <str or null>}},
  "inventory": null | {{"product_query": "<product words>"}},
  "reason": "<max 15 words>"}}

Allowed incident filter values (use only these, otherwise null):
{allowed}

Question: {question}"""


def _clean_ticket(raw: dict | None) -> TicketLookupInput | None:
    if not raw:
        return None
    data = {"ticket_id": raw.get("ticket_id")}
    for field, values in ALLOWED.items():
        value = raw.get(field)
        if isinstance(value, str) and value.strip().lower() in values:
            data[field] = value.strip().lower()
    try:
        return TicketLookupInput(**data)
    except ValidationError:
        return None  # e.g. no id and no valid filter left


def _parse_plan(text: str) -> RoutePlan:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("no JSON object in router output")
    raw = json.loads(match.group(0))
    inventory = None
    if isinstance(raw.get("inventory"), dict) and raw["inventory"].get("product_query"):
        inventory = InventoryLookupInput(product_query=str(raw["inventory"]["product_query"])[:100])
    plan = RoutePlan(
        use_knowledge_base=bool(raw.get("use_knowledge_base")),
        ticket=_clean_ticket(raw.get("ticket") if isinstance(raw.get("ticket"), dict) else None),
        inventory=inventory,
        router="llm",
        reason=str(raw.get("reason", ""))[:200],
    )
    if not plan.sources():
        plan.use_knowledge_base = True  # nothing usable chosen: try the knowledge base
    return plan


_TICKET_ID = re.compile(r"\b(?:ticket|incident|case|caso|incidente)\s*(?:n(?:o|º|°)\.?|number|#)?\s*#?\s*(\d{1,7})\b", re.I)
_STOCK = re.compile(r"\b(stock|inventory|inventario|in stock|how many|cu[aá]nt[oa]s|do we have|tenemos)\b", re.I)
_POLICY = re.compile(r"\b(policy|pol[ií]tica|fee|charge|cobr|cancel|insurance|seguro|coverage|referral|"
                     r"derivaci|checklist|bring|traer|reminder|no-show)\w*", re.I)


def rules_plan(question: str, reason: str = "rules fallback") -> RoutePlan:
    """Deterministic routing used when the model is unavailable or answers badly."""
    ticket = None
    if m := _TICKET_ID.search(question):
        ticket = TicketLookupInput(ticket_id=int(m.group(1)))
    inventory = None
    if _STOCK.search(question) and not ticket:
        inventory = InventoryLookupInput(product_query=question[:100])
    use_kb = bool(_POLICY.search(question)) or not (ticket or inventory)
    return RoutePlan(use_knowledge_base=use_kb, ticket=ticket, inventory=inventory,
                     router="rules", reason=reason)


def _ask_model(question: str) -> str:
    from data.pipelines.rag import GENERATION_MODEL
    from data.process.rag import get_llm_client

    allowed = "\n".join(f"- {k}: {', '.join(v)}" for k, v in ALLOWED.items()) or "- (none)"
    response = get_llm_client().chat.completions.create(
        model=GENERATION_MODEL,
        messages=[{"role": "user", "content": ROUTER_PROMPT.format(allowed=allowed, question=question)}],
        temperature=0,
    )
    return response.choices[0].message.content or ""


def plan_route(question: str) -> RoutePlan:
    try:
        return _parse_plan(_ask_model(question))
    except Exception as exc:  # gateway down, timeout, bad JSON, invalid fields...
        logger.warning("router model failed (%s); using rules", type(exc).__name__)
        return rules_plan(question, reason=f"rules fallback ({type(exc).__name__})")
