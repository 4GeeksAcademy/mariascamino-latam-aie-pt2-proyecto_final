"""POST /agent/query and trace endpoints. RAG functions are mocked: no network."""

import pytest

import data.pipelines.rag as rag
from services.agent import nodes
from services.agent.router import RoutePlan

CHUNK = {"source_document": "appointment-policy", "section": "Cancellation policy",
         "chunk_index": 1, "text": "50 USD", "score": 0.63}


@pytest.fixture
def fake_rag(monkeypatch):
    calls = {"retrieve": 0, "generate": 0}

    def retrieve(question, **kwargs):
        calls["retrieve"] += 1
        return [] if "France" in question else [CHUNK]

    def generate_answer(question, context):
        calls["generate"] += 1
        return "Private-pay patients are charged 50 USD."

    monkeypatch.setattr(rag, "retrieve", retrieve)
    monkeypatch.setattr(rag, "generate_answer", generate_answer)
    monkeypatch.setattr(nodes, "plan_route", lambda q: RoutePlan(use_knowledge_base=True))
    return calls


def test_answer_comes_from_the_graph(client, user, auth_headers, fake_rag):
    res = client.post("/agent/query", json={"question": "Cancel 12h before?"}, headers=auth_headers(user))

    assert res.status_code == 200
    body = res.json()
    assert body["answer"] == "Private-pay patients are charged 50 USD."
    assert set(body) == {"answer", "run_id"}  # no chunks or scores
    assert fake_rag == {"retrieve": 1, "generate": 1}


def test_no_context_answers_honestly_without_generation(client, user, auth_headers, fake_rag):
    res = client.post("/agent/query", json={"question": "What is the capital of France?"},
                      headers=auth_headers(user))

    assert res.status_code == 200
    assert "don't have information" in res.json()["answer"]
    assert fake_rag["generate"] == 0


def test_empty_question_is_rejected_by_the_graph(client, user, auth_headers, fake_rag):
    res = client.post("/agent/query", json={"question": "   "}, headers=auth_headers(user))

    assert res.status_code == 422
    assert res.json()["detail"] == "Please write a question."
    assert fake_rag["retrieve"] == 0


def test_node_failure_is_a_clean_503(client, user, auth_headers, monkeypatch):
    monkeypatch.setattr(nodes, "plan_route", lambda q: RoutePlan(use_knowledge_base=True))
    monkeypatch.setattr(rag, "retrieve", lambda q, **k: [CHUNK])

    def boom(q, c):
        raise RuntimeError("Traceback ... api_key=sk-secret at llm.4geeks.ai")

    monkeypatch.setattr(rag, "generate_answer", boom)

    res = client.post("/agent/query", json={"question": "Cancel fee?"}, headers=auth_headers(user))

    assert res.status_code == 503
    assert "sk-secret" not in res.text and "Traceback" not in res.text
    assert res.headers["X-Agent-Run-Id"]


def test_admin_can_read_the_trace_of_a_run(client, user, admin, auth_headers, fake_rag):
    run_id = client.post("/agent/query", json={"question": "Cancel 12h before?"},
                         headers=auth_headers(user)).json()["run_id"]

    trace = client.get(f"/agent/runs/{run_id}", headers=auth_headers(admin)).json()

    assert trace["route"] == "receive_question > route_question > retrieve > generate_answer"
    assert trace["sources_used"] == "knowledge_base"
    assert trace["steps"][2]["output"]["retrieved"][0]["section"] == "Cancellation policy"
    assert len(trace["checkpoints"]) >= 4


def test_traces_are_admin_only(client, user, auth_headers):
    assert client.get("/agent/runs", headers=auth_headers(user)).status_code == 403


def test_requires_login(client):
    assert client.post("/agent/query", json={"question": "hello there"}).status_code == 401


def test_the_callers_token_reaches_the_tools_but_not_the_trace(client, user, admin, auth_headers, monkeypatch):
    """The ticket tool gets the coordinator's own JWT; it's never written to the trace."""
    from services.agent.tools import contracts, incidents  # noqa: F401
    seen = {}

    def fake_lookup(query, *, auth_token=None):
        seen["token"] = auth_token
        return contracts.TicketLookupOutput(status="not_found", request="GET /api/incidents/999")

    monkeypatch.setattr(nodes, "lookup_tickets", fake_lookup)
    monkeypatch.setattr(nodes, "plan_route", lambda q: RoutePlan(
        ticket=contracts.TicketLookupInput(ticket_id=999)))
    headers = auth_headers(user)

    res = client.post("/agent/query", json={"question": "Status of ticket 999?"}, headers=headers)

    assert res.status_code == 200
    assert "couldn't find ticket #999" in res.json()["answer"]
    token = headers["Authorization"].split()[1]
    assert seen["token"] == token
    trace = client.get(f"/agent/runs/{res.json()['run_id']}", headers=auth_headers(admin)).json()
    assert token not in str(trace)
    assert trace["status"] == "tool_fallback"
