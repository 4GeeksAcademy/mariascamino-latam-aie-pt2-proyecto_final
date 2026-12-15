"""POST /knowledge/query — the router only forwards to data/pipelines/rag.query()."""

import routers.knowledge as knowledge


def test_returns_only_the_generated_answer(client, user, auth_headers, monkeypatch):
    asked = []
    monkeypatch.setattr(knowledge, "query", lambda q: asked.append(q) or "No charge if you cancel 24h+ ahead.")

    res = client.post(
        "/knowledge/query",
        json={"question": "  Is there a charge for cancelling 12 hours in advance?  "},
        headers=auth_headers(user),
    )

    assert res.status_code == 200
    assert res.json() == {"answer": "No charge if you cancel 24h+ ahead."}  # no chunks, no scores
    assert asked == ["Is there a charge for cancelling 12 hours in advance?"]


def test_requires_login(client, monkeypatch):
    monkeypatch.setattr(knowledge, "query", lambda q: "should not be called")
    assert client.post("/knowledge/query", json={"question": "Hello there"}).status_code == 401


def test_rejects_empty_question(client, user, auth_headers):
    res = client.post("/knowledge/query", json={"question": ""}, headers=auth_headers(user))
    assert res.status_code == 422


def test_pipeline_failure_is_a_clean_503(client, user, auth_headers, monkeypatch):
    def boom(q):
        raise RuntimeError("qdrant is down at http://qdrant:6333")

    monkeypatch.setattr(knowledge, "query", boom)

    res = client.post("/knowledge/query", json={"question": "Medicaid in Georgia?"}, headers=auth_headers(user))

    assert res.status_code == 503
    assert "qdrant" not in res.text.lower()
