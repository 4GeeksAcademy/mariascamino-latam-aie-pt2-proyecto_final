"""HealthCore coordinator agent as a LangGraph state machine (Parts 1 + 2).

    START
      │
      ▼
    receive_question ──invalid──▶ reject_question ──▶ END
      │ valid
      ▼
    route_question                       (decides the sources from the question)
      │ next_step
      ├──▶ lookup_ticket     ──next_step──┐   live incident manager (tool)
      ├──▶ lookup_inventory  ──next_step──┤   live inventory manager (tool)
      ├──▶ retrieve          ──next_step──┤   RAG knowledge base
      │                                   ▼
      ├──▶ generate_answer ──▶ END          something usable was found
      ├──▶ tool_fallback_answer ──▶ END     a tool failed / ticket not found, nothing else to say
      └──▶ no_context_answer ──▶ END        nothing above the RAG threshold

``next_step`` runs the planned sources in a fixed order (tickets, stock, knowledge
base), skipping the ones the plan doesn't need, then picks the answer node.

- ``build_graph()`` wires and compiles once, at API startup; it fails with
  ``GraphStructureError`` if any node is unreachable from START or can't reach END.
- Checkpointing: every super-step is saved under ``thread_id = run_id``;
  ``get_checkpoints()`` lists them and ``resume_run()`` continues a failed run.
- Tracing: ``run_agent()`` streams node updates and stores one trace per run
  (tracing.py), including which sources were used and in what order.
- Credentials: the coordinator's token goes in the runtime context
  (``AgentContext``), never in the state or the checkpoints.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from . import nodes
from .nodes import (  # noqa: F401  (re-exported: node names used by tests and traces)
    GENERATE, LOOKUP_INVENTORY, LOOKUP_TICKET, NO_CONTEXT, RECEIVE, REJECT, RETRIEVE, ROUTE,
    TOOL_FALLBACK,
)
from .state import AgentContext, AgentState
from .tracing import TraceStore, now_iso, summarize_output

logger = logging.getLogger(__name__)

REPO_ROOT = Path(os.getenv("REPO_ROOT") or Path(__file__).resolve().parents[2])
STATE_DIR = Path(os.getenv("AGENT_STATE_DIR") or REPO_ROOT / ".agent_state")

# Where next_step may go from each node: the sources that come later in the fixed
# order (tickets -> stock -> knowledge base), or an answer node.
_ANSWERS = [GENERATE, TOOL_FALLBACK, NO_CONTEXT]
NEXT_FROM = {
    ROUTE: [LOOKUP_TICKET, LOOKUP_INVENTORY, RETRIEVE, *_ANSWERS],
    LOOKUP_TICKET: [LOOKUP_INVENTORY, RETRIEVE, *_ANSWERS],
    LOOKUP_INVENTORY: [RETRIEVE, *_ANSWERS],
    RETRIEVE: _ANSWERS,
}


class GraphStructureError(ValueError):
    """The graph is wired wrong (unreachable node, dead end...)."""


class AgentRunError(RuntimeError):
    """A node failed during a run. The trace (with failed_node) is already saved."""

    def __init__(self, run_id: str, failed_node: str | None, cause: Exception) -> None:
        super().__init__(f"Agent run {run_id} failed at node {failed_node!r}: {cause}")
        self.run_id = run_id
        self.failed_node = failed_node
        self.cause = cause


@dataclass(frozen=True)
class AgentResult:
    run_id: str
    status: str  # answered | no_context | tool_fallback | rejected
    answer: str


# --------------------------------------------------------------------------- #
# Build + compile
# --------------------------------------------------------------------------- #
def _wire(graph: StateGraph) -> StateGraph:
    graph.add_node(RECEIVE, nodes.receive_question)
    graph.add_node(REJECT, nodes.reject_question)
    graph.add_node(ROUTE, nodes.route_question)
    graph.add_node(LOOKUP_TICKET, nodes.lookup_ticket)
    graph.add_node(LOOKUP_INVENTORY, nodes.lookup_stock)
    graph.add_node(RETRIEVE, nodes.retrieve_context)
    graph.add_node(GENERATE, nodes.generate_response)
    graph.add_node(NO_CONTEXT, nodes.answer_no_context)
    graph.add_node(TOOL_FALLBACK, nodes.tool_fallback_answer)

    graph.add_edge(START, RECEIVE)
    graph.add_conditional_edges(RECEIVE, nodes.route_after_receive,
                                {"valid": ROUTE, "invalid": REJECT})
    # After routing and after each source, next_step picks the next planned source
    # or, once all are done, the answer node.
    for source, targets in NEXT_FROM.items():
        graph.add_conditional_edges(source, nodes.next_step, {t: t for t in targets})
    for terminal in (GENERATE, NO_CONTEXT, TOOL_FALLBACK, REJECT):
        graph.add_edge(terminal, END)
    return graph


def validate_structure(compiled) -> None:
    """Every node must be reachable from START and must be able to reach END."""
    drawable = compiled.get_graph()
    start, end = "__start__", "__end__"
    edges: dict[str, set[str]] = {}
    reverse: dict[str, set[str]] = {}
    for e in drawable.edges:
        edges.setdefault(e.source, set()).add(e.target)
        reverse.setdefault(e.target, set()).add(e.source)

    def reach(origin: str, adjacency: dict[str, set[str]]) -> set[str]:
        seen, todo = {origin}, [origin]
        while todo:
            for nxt in adjacency.get(todo.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return seen

    all_nodes = set(drawable.nodes)
    unreachable = all_nodes - reach(start, edges)
    dead_ends = all_nodes - reach(end, reverse)
    problems = []
    if unreachable:
        problems.append(f"not reachable from START: {sorted(unreachable)}")
    if dead_ends:
        problems.append(f"cannot reach END: {sorted(dead_ends)}")
    if problems:
        raise GraphStructureError("Invalid agent graph — " + "; ".join(problems))


def build_graph(checkpointer=None, *, wire=_wire):
    """Wire and compile the graph. Raises at build time on structural errors."""
    graph = wire(StateGraph(AgentState, context_schema=AgentContext))
    compiled = graph.compile(checkpointer=checkpointer)  # LangGraph's own checks
    validate_structure(compiled)                          # + reachability checks
    return compiled


def make_sqlite_checkpointer(path: Path | str):
    from langgraph.checkpoint.sqlite import SqliteSaver

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))


@lru_cache(maxsize=1)
def get_agent():
    """The compiled graph used by the API (compiled once, at import/startup)."""
    return build_graph(make_sqlite_checkpointer(STATE_DIR / "checkpoints.sqlite"))


@lru_cache(maxsize=1)
def get_trace_store() -> TraceStore:
    return TraceStore(STATE_DIR / "traces.sqlite")


# --------------------------------------------------------------------------- #
# Run, inspect, resume
# --------------------------------------------------------------------------- #
def _config(run_id: str) -> dict:
    return {"configurable": {"thread_id": run_id}}


def get_checkpoints(run_id: str, agent=None) -> list[dict]:
    """Checkpoints of one run, oldest first: step number and the node(s) due next."""
    agent = agent or get_agent()
    history = list(agent.get_state_history(_config(run_id)))
    return [
        {
            "step": snap.metadata.get("step") if snap.metadata else None,
            "next": list(snap.next),
            "checkpoint_id": snap.config["configurable"].get("checkpoint_id"),
            "state_keys": sorted(snap.values.keys()) if snap.values else [],
        }
        for snap in reversed(history)
    ]


def _status(route: list[str]) -> str:
    if REJECT in route:
        return "rejected"
    if NO_CONTEXT in route:
        return "no_context"
    if TOOL_FALLBACK in route:
        return "tool_fallback"
    return "answered"


def sources_used(route: list[str]) -> list[str]:
    """Data sources the run actually read, in order (knowledge_base / incident_manager / ...)."""
    return [nodes.NODE_SOURCE[n] for n in route if n in nodes.NODE_SOURCE]


def _execute(run_id: str, graph_input, agent, store: TraceStore, question: str,
             prior_steps: list[dict] | None = None, auth_token: str | None = None) -> AgentResult:
    context = AgentContext(auth_token=auth_token or os.getenv("AGENT_API_TOKEN") or None)
    steps = list(prior_steps or [])
    started = time.perf_counter()
    last = started
    final: dict = {}
    try:
        for update in agent.stream(graph_input, _config(run_id), context=context, stream_mode="updates"):
            for node_name, output in update.items():
                now = time.perf_counter()
                steps.append({
                    "order": len(steps) + 1,
                    "node": node_name,
                    "duration_ms": round((now - last) * 1000, 1),
                    "output": summarize_output(node_name, output),
                })
                last = now
                final.update(output or {})
    except Exception as exc:
        pending = agent.get_state(_config(run_id)).next
        failed_node = pending[0] if pending else None
        store.save({
            "run_id": run_id, "created_at": now_iso(), "question": question,
            "status": "error", "route": " > ".join(s["node"] for s in steps),
            "sources_used": " > ".join(sources_used([s["node"] for s in steps])),
            "answer": None, "error": f"{type(exc).__name__}: {exc}"[:500],
            "failed_node": failed_node,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "steps": steps, "checkpoints": get_checkpoints(run_id, agent),
        })
        logger.error("agent run %s failed at %s", run_id, failed_node, exc_info=exc)
        raise AgentRunError(run_id, failed_node, exc) from exc

    state = agent.get_state(_config(run_id)).values
    route = [s["node"] for s in steps]
    result = AgentResult(run_id=run_id, status=_status(route), answer=state.get("answer", ""))
    store.save({
        "run_id": run_id, "created_at": now_iso(), "question": question,
        "status": result.status, "route": " > ".join(route), "answer": result.answer,
        "sources_used": " > ".join(sources_used(route)),
        "error": state.get("error"), "failed_node": None,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "steps": steps, "checkpoints": get_checkpoints(run_id, agent),
    })
    return result


def run_agent(question: str, *, agent=None, store: TraceStore | None = None,
              run_id: str | None = None, auth_token: str | None = None) -> AgentResult:
    """Run the graph once for ``question`` and store its trace.

    ``auth_token``: the coordinator's JWT, forwarded to the live services by the
    tool nodes (falls back to ``AGENT_API_TOKEN`` for scripts). Never stored.
    """
    run_id = run_id or uuid.uuid4().hex
    return _execute(run_id, {"question": question}, agent or get_agent(),
                    store or get_trace_store(), question, auth_token=auth_token)


def resume_run(run_id: str, *, agent=None, store: TraceStore | None = None,
               auth_token: str | None = None) -> AgentResult:
    """Continue a failed run from its last checkpoint (finished nodes don't re-run)."""
    agent = agent or get_agent()
    store = store or get_trace_store()
    previous = store.get(run_id)
    if previous is None or not agent.get_state(_config(run_id)).next:
        raise ValueError(f"Run {run_id} has nothing to resume.")
    return _execute(run_id, None, agent, store, previous["question"],
                    prior_steps=previous["steps"], auth_token=auth_token)
