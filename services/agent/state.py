"""Agent state: the minimum each node needs to decide the next step.

Why no conversation history: the coordinator assistant is single-turn. Every
question is answered from the knowledge base on its own, and no node ever
looks at a previous turn. Carrying history would only make the state (and
every checkpoint and trace) bigger and could drag patient details typed in an
earlier question into later prompts. If multi-turn is needed later (Part 2),
it gets added here on purpose, with a reason.
"""
from __future__ import annotations

from typing import TypedDict


class AgentState(TypedDict, total=False):
    question: str        # the coordinator's question, normalised by receive_question
    context: list[dict]  # payloads returned by retrieve() (already above min_score)
    answer: str          # final text for the coordinator
    error: str | None    # set when the input is rejected; routes the run to END
