"""POST /agent/query and trace endpoints. RAG functions are mocked: no network."""

import pytest

import data.pipelines.rag as rag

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

    assert trace["route"] == "receive_question > retrieve > generate_answer"
    assert trace["steps"][1]["output"]["retrieved"][0]["section"] == "Cancellation policy"
    assert len(trace["checkpoints"]) >= 4


def test_traces_are_admin_only(client, user, auth_headers):
    assert client.get("/agent/runs", headers=auth_headers(user)).status_code == 403


def test_requires_login(client):
    assert client.post("/agent/query", json={"question": "hello there"}).status_code == 401
