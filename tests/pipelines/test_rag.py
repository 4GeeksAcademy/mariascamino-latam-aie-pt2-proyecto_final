"""Unit tests for the HealthCore RAG pipeline (Milestone 7).

No network: Qdrant, the embeddings model and the generation model are mocked.
Run: python -m pytest tests/pipelines/test_rag.py
"""
from types import SimpleNamespace

import pytest

import data.pipelines.rag as rag
from data.process.rag import COLLECTION_NAME, SOURCE_DOCUMENTS, chunk_document, load_chunks


def hit(score: float, text: str, **payload):
    """Stand-in for a qdrant_client ScoredPoint."""
    return SimpleNamespace(
        id=text,
        score=score,
        payload={"source_document": "appointment-policy", "section": "S", "text": text, **payload},
    )


@pytest.fixture
def fake_embed(monkeypatch):
    calls = []

    def _embed(text):
        calls.append(text)
        return [0.1, 0.2, 0.3]

    monkeypatch.setattr(rag, "embed", _embed)
    return calls


# --------------------------------------------------------------------------- #
# retrieve()
# --------------------------------------------------------------------------- #
def test_retrieve_excludes_hits_below_min_score(monkeypatch, fake_embed):
    monkeypatch.setattr(rag, "_search", lambda vector, k: [hit(0.82, "a"), hit(0.55, "b"), hit(0.20, "c")])

    results = rag.retrieve("cancellation fee", k=5, min_score=0.5)

    assert [r["text"] for r in results] == ["a", "b"]
    assert all(r["score"] >= 0.5 for r in results)


def test_retrieve_can_return_fewer_than_k(monkeypatch, fake_embed):
    monkeypatch.setattr(rag, "_search", lambda vector, k: [hit(0.9, "a"), hit(0.3, "b"), hit(0.1, "c")])

    results = rag.retrieve("question", k=3, min_score=0.5)

    assert len(results) == 1 < 3


def test_retrieve_returns_empty_list_when_nothing_clears_threshold(monkeypatch, fake_embed):
    monkeypatch.setattr(rag, "_search", lambda vector, k: [hit(0.2, "a"), hit(0.1, "b")])

    assert rag.retrieve("capital of France?", k=5, min_score=0.5) == []


def test_retrieve_returns_plain_payload_dicts_not_sdk_objects(monkeypatch, fake_embed):
    monkeypatch.setattr(rag, "_search", lambda vector, k: [hit(0.9, "a", chunk_index=3)])

    [result] = rag.retrieve("q", min_score=0.5)

    assert isinstance(result, dict)
    assert result["source_document"] == "appointment-policy"
    assert result["section"] == "S"
    assert result["chunk_index"] == 3


def test_retrieve_embeds_the_query_and_passes_k(monkeypatch, fake_embed):
    seen = {}

    def _search(vector, k):
        seen.update(vector=vector, k=k)
        return []

    monkeypatch.setattr(rag, "_search", _search)
    rag.retrieve("How long does a referral take?", k=4, min_score=0.5)

    assert fake_embed == ["How long does a referral take?"]
    assert seen == {"vector": [0.1, 0.2, 0.3], "k": 4}


def test_search_uses_briefing_collection(monkeypatch):
    captured = {}

    class FakeClient:
        def query_points(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(points=[])

    monkeypatch.setattr(rag, "get_qdrant_client", lambda: FakeClient())
    rag._search([0.0], 3)

    assert captured["collection_name"] == COLLECTION_NAME == "healthcore_knowledge"
    assert captured["limit"] == 3


# --------------------------------------------------------------------------- #
# query() / generate_answer()
# --------------------------------------------------------------------------- #
CHUNK = {
    "source_document": "appointment-policy",
    "document_title": "Appointment and Cancellation Policy",
    "section": "Cancellation policy",
    "text": "- Cancelling less than 24 hours in advance, or no-show: 50 USD charge.",
    "score": 0.81,
}


def test_query_returns_the_generation_model_output(monkeypatch):
    monkeypatch.setattr(rag, "retrieve", lambda q: [CHUNK])
    monkeypatch.setattr(rag, "_complete", lambda messages: "Yes, a 50 USD fee applies for private-pay patients.")

    answer = rag.query("Is there a charge for cancelling 12 hours in advance?")

    assert answer == "Yes, a 50 USD fee applies for private-pay patients."


def test_query_never_returns_raw_chunk_text(monkeypatch):
    monkeypatch.setattr(rag, "retrieve", lambda q: [CHUNK])
    monkeypatch.setattr(rag, "_complete", lambda messages: "Generated answer")

    answer = rag.query("cancellation fee?")

    assert CHUNK["text"] not in answer
    assert "score" not in answer


def test_query_is_retrieve_then_generate_answer(monkeypatch):
    calls = []
    monkeypatch.setattr(rag, "retrieve", lambda q: calls.append(("retrieve", q)) or [CHUNK])

    def _generate(question, context):
        calls.append(("generate", question, context))
        return "ok"

    monkeypatch.setattr(rag, "generate_answer", _generate)

    assert rag.query("q?") == "ok"
    assert calls == [("retrieve", "q?"), ("generate", "q?", [CHUNK])]


def test_generate_answer_puts_retrieved_context_in_the_prompt(monkeypatch):
    seen = {}
    monkeypatch.setattr(rag, "_complete", lambda messages: seen.setdefault("messages", messages) and "ok")

    rag.generate_answer("Cancellation fee?", [CHUNK])

    system, user = seen["messages"]
    assert system["role"] == "system" and "ONLY" in system["content"]
    assert CHUNK["text"] in user["content"]
    assert "Appointment and Cancellation Policy > Cancellation policy" in user["content"]
    assert "0.81" not in user["content"]  # scores never go to the model either


def test_query_with_no_context_still_goes_through_the_model(monkeypatch):
    seen = {}
    monkeypatch.setattr(rag, "retrieve", lambda q: [])

    def _complete(messages):
        seen["user"] = messages[1]["content"]
        return "The knowledge base doesn't have information about that."

    monkeypatch.setattr(rag, "_complete", _complete)

    answer = rag.query("What is the capital of France?")

    assert rag.NO_CONTEXT_MARKER in seen["user"]
    assert answer == "The knowledge base doesn't have information about that."


def test_system_prompt_encodes_briefing_rules():
    prompt = rag.SYSTEM_PROMPT
    assert "Tom Callahan" in prompt  # unlisted insurers -> verify with billing
    assert "United States" in prompt and "United Kingdom" in prompt
    assert "Medicare or Medicaid" in prompt  # never charged a no-show fee


def test_query_rejects_empty_question():
    with pytest.raises(ValueError):
        rag.query("   ")


def test_generate_answer_raises_on_empty_model_output(monkeypatch):
    monkeypatch.setattr(rag, "_complete", lambda messages: "")
    with pytest.raises(RuntimeError):
        rag.generate_answer("q", [CHUNK])


# --------------------------------------------------------------------------- #
# Chunking (setup input)
# --------------------------------------------------------------------------- #
def test_every_briefing_document_yields_at_least_three_chunks():
    chunks = load_chunks()
    for source_document in SOURCE_DOCUMENTS.values():
        assert sum(c.source_document == source_document for c in chunks) >= 3


def test_chunks_carry_briefing_payload_fields():
    for chunk in load_chunks():
        payload = chunk.payload()
        assert payload["company"] == "healthcore"
        assert payload["language"] == "en"
        assert payload["source_document"] in SOURCE_DOCUMENTS.values()
        assert payload["section"] and payload["text"]
        assert isinstance(payload["chunk_index"], int)


def test_point_ids_are_deterministic_and_unique():
    first = [c.point_id for c in load_chunks()]
    second = [c.point_id for c in load_chunks()]
    assert first == second
    assert len(set(first)) == len(first)


def test_chunking_keeps_lists_with_their_label_and_unwraps_lines():
    doc = (
        "# Policy\n\nIntro sentence that introduces the rules:\n\n"
        "Fees:\n- Cancelling late: 50 USD\n  for private-pay patients.\n- Medicare: no fee.\n\n"
        "Standalone rule about reminders, wrapped\nacross two lines.\n"
    )
    chunks = chunk_document(doc, "appointment-policy")

    assert [c.section for c in chunks] == ["Fees", "Standalone rule about reminders"]
    assert chunks[0].text.startswith("Intro sentence")  # lead-in glued to its list
    assert "- Cancelling late: 50 USD for private-pay patients." in chunks[0].text
    assert "\n" not in chunks[1].text  # wrapped paragraph rebuilt as one line


def test_cancellation_rules_stay_in_one_chunk():
    """The Medicare/Medicaid exception must travel with the fee it qualifies."""
    [chunk] = [c for c in load_chunks() if c.section == "Cancellation policy"]
    assert "50 USD" in chunk.text and "Medicare or Medicaid" in chunk.text
