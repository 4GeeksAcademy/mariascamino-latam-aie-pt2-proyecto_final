"""Agent state: the minimum each node needs to decide the next step.

Why no conversation history: the coordinator assistant is single-turn. Every
question is answered on its own, and no node ever looks at a previous turn.
Carrying history would only make the state (and every checkpoint and trace)
bigger and could drag patient details typed in an earlier question into later
prompts.

Part 2 adds the route plan and one result slot per tool. The presence of a
result (or of ``context``) is how ``next_step`` knows a source was already
used, so no extra bookkeeping is needed.

Credentials are NOT state: the coordinator's token travels in the runtime
context (``AgentContext``), which LangGraph passes to nodes but never writes
into checkpoints.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


class AgentState(TypedDict, total=False):
    question: str            # the coordinator's question, normalised by receive_question
    plan: dict               # RoutePlan (router.py): which sources this question needs
    ticket_result: dict      # TicketLookupOutput from the incident manager
    inventory_result: dict   # InventoryLookupOutput from the inventory manager
    context: list[dict]      # payloads returned by retrieve() (already above min_score)
    answer: str              # final text for the coordinator
    error: str | None        # set when the input is rejected; routes the run to END


@dataclass
class AgentContext:
    """Per-run values the nodes need but that must never be checkpointed."""

    auth_token: str | None = None  # the coordinator's JWT, forwarded to the live services
