"""Unit tests for the LangGraph agent: structure, routing, checkpointing, tracing.

RAG functions are mocked, so these run offline. Run all agent tests + evals:
    python -m pytest tests/pipelines/
"""
import pytest
from langgraph.checkpoint.memory import InMemorySaver

import data.pipelines.rag as rag
from services.agent import graph as G
from services.agent import nodes
from services.agent.router import RoutePlan
from services.agent.state import AgentState
from services.agent.tracing import TraceStore

CHUNK = {"source_document": "appointment-policy", "section": "Cancellation policy",
         "chunk_index": 1, "text": "50 USD ...", "score": 0.63}


@pytest.fixture
def calls(monkeypatch):
    seen = {"retrieve": [], "generate": []}

    def retrieve(question, **kwargs):
        seen["retrieve"].append(question)
        return [] if "France" in question else [CHUNK]

    def generate_answer(question, context):
        seen["generate"].append((question, context))
        return "Private-pay patients are charged 50 USD."

    monkeypatch.setattr(rag, "retrieve", retrieve)
    monkeypatch.setattr(rag, "generate_answer", generate_answer)
    # Part 1 questions are policy questions: the router sends them to the knowledge base.
    monkeypatch.setattr(nodes, "plan_route", lambda q: RoutePlan(use_knowledge_base=True))
    return seen


@pytest.fixture
def agent():
    return G.build_graph(InMemorySaver())


@pytest.fixture
def store():
    return TraceStore()  # in-memory SQLite


# --------------------------------------------------------------------------- #
# Structure / compilation
# --------------------------------------------------------------------------- #
def test_graph_compiles_with_the_expected_nodes(agent):
    assert set(agent.get_graph().nodes) == {
        "__start__", "__end__", G.RECEIVE, G.REJECT, G.ROUTE, G.LOOKUP_TICKET, G.LOOKUP_INVENTORY,
        G.RETRIEVE, G.GENERATE, G.NO_CONTEXT, G.TOOL_FALLBACK}


def test_compilation_fails_on_a_disconnected_node():
    def wire_with_orphan(graph):
        G._wire(graph)
        graph.add_node("escalate_to_billing", lambda state: {})  # never connected
        return graph

    with pytest.raises(G.GraphStructureError, match="escalate_to_billing"):
        G.build_graph(wire=wire_with_orphan)


def test_compilation_fails_on_an_edge_to_a_missing_node():
    def wire_with_typo(graph):
        G._wire(graph)
        graph.add_edge(G.GENERATE, "generat_answer")  # typo
        return graph

    with pytest.raises(ValueError, match="generat_answer"):
        G.build_graph(wire=wire_with_typo)


def test_state_is_minimal_and_has_no_history():
    assert set(AgentState.__annotations__) == {
        "question", "plan", "ticket_result", "inventory_result", "context", "answer", "error"}
    assert not {"messages", "history"} & set(AgentState.__annotations__)


# --------------------------------------------------------------------------- #
# Conditional edges
# --------------------------------------------------------------------------- #
def test_question_with_context_goes_receive_retrieve_generate(agent, store, calls):
    result = G.run_agent("Cancel 12h before?", agent=agent, store=store)

    assert result.status == "answered"
    assert store.get(result.run_id)["route"] == "receive_question > route_question > retrieve > generate_answer"


def test_generation_reuses_the_retrieved_context(agent, store, calls):
    G.run_agent("  Cancel   12h before? ", agent=agent, store=store)

    assert calls["retrieve"] == ["Cancel 12h before?"]               # normalised, searched once
    assert calls["generate"] == [("Cancel 12h before?", [CHUNK])]    # same chunks, no 2nd search


def test_no_context_routes_to_honest_answer_without_generation(agent, store, calls):
    result = G.run_agent("What is the capital of France?", agent=agent, store=store)

    assert result.status == "no_context"
    assert result.answer == nodes.NO_CONTEXT_ANSWER
    assert calls["generate"] == []


@pytest.mark.parametrize("question", ["", "  ", "hi"])
def test_empty_question_is_rejected_before_retrieval(agent, store, calls, question):
    result = G.run_agent(question, agent=agent, store=store)

    assert result.status == "rejected"
    assert store.get(result.run_id)["route"] == "receive_question > reject_question"
    assert calls["retrieve"] == []


def test_too_long_question_is_rejected(agent, store, calls):
    result = G.run_agent("x" * 1200, agent=agent, store=store)
    assert result.status == "rejected" and "too long" in result.answer


# --------------------------------------------------------------------------- #
# Checkpointing
# --------------------------------------------------------------------------- #
def test_every_transition_is_checkpointed(agent, store, calls):
    result = G.run_agent("Cancel 12h before?", agent=agent, store=store)

    checkpoints = G.get_checkpoints(result.run_id, agent)
    assert [c["next"] for c in checkpoints] == [
        ["__start__"], [G.RECEIVE], [G.ROUTE], [G.RETRIEVE], [G.GENERATE], []]
    assert "context" in checkpoints[4]["state_keys"]  # state after retrieve, before generate


def test_failed_run_can_be_resumed_without_retrieving_again(agent, store, monkeypatch):
    retrieved = []
    monkeypatch.setattr(rag, "retrieve", lambda q, **k: retrieved.append(q) or [CHUNK])
    attempts = []

    def flaky_generate(question, context):
        attempts.append(1)
        if len(attempts) == 1:
            raise TimeoutError("gateway timeout")
        return "Recovered answer"

    monkeypatch.setattr(rag, "generate_answer", flaky_generate)
    monkeypatch.setattr(nodes, "plan_route", lambda q: RoutePlan(use_knowledge_base=True))

    with pytest.raises(G.AgentRunError) as err:
        G.run_agent("Cancel fee?", agent=agent, store=store, run_id="run-1")
    assert err.value.failed_node == G.GENERATE
    assert store.get("run-1")["status"] == "error"

    result = G.resume_run("run-1", agent=agent, store=store)

    assert result.answer == "Recovered answer"
    assert len(retrieved) == 1  # retrieve's checkpoint was reused
    assert store.get("run-1")["route"] == "receive_question > route_question > retrieve > generate_answer"


# --------------------------------------------------------------------------- #
# Traces
# --------------------------------------------------------------------------- #
def test_trace_is_stored_and_queryable_after_the_run(agent, store, calls):
    result = G.run_agent("Cancel 12h before?", agent=agent, store=store)

    trace = store.get(result.run_id)
    assert [s["node"] for s in trace["steps"]] == [G.RECEIVE, G.ROUTE, G.RETRIEVE, G.GENERATE]
    assert [s["order"] for s in trace["steps"]] == [1, 2, 3, 4]
    assert trace["sources_used"] == "knowledge_base"
    retrieved = trace["steps"][2]["output"]["retrieved"]
    assert retrieved == [{"source_document": "appointment-policy", "section": "Cancellation policy",
                          "chunk_index": 1, "score": 0.63}]
    assert "text" not in retrieved[0]  # chunk text is not copied into traces
    assert trace["answer"] == "Private-pay patients are charged 50 USD."
    assert store.list_runs(status="answered")[0]["run_id"] == result.run_id


def test_sqlite_trace_store_persists_to_disk(tmp_path, agent, calls):
    path = tmp_path / "traces.sqlite"
    result = G.run_agent("Cancel 12h before?", agent=agent, store=TraceStore(path))

    reopened = TraceStore(path)  # e.g. another process, after the run
    assert reopened.get(result.run_id)["status"] == "answered"


def test_sqlite_checkpointer_persists_runs(tmp_path, store, calls):
    agent = G.build_graph(G.make_sqlite_checkpointer(tmp_path / "checkpoints.sqlite"))
    result = G.run_agent("Cancel 12h before?", agent=agent, store=store)

    fresh = G.build_graph(G.make_sqlite_checkpointer(tmp_path / "checkpoints.sqlite"))
    assert len(G.get_checkpoints(result.run_id, fresh)) == 6
