# RAG design — HealthCore knowledge base (Milestone 7)

Assistant for HealthCore's **patient coordinators** (Priya Nair's memo). It answers
front-desk questions about insurance, appointments, referrals and new-patient
paperwork the way the clinic's best service salesperson would: clear, empathetic,
and never inventing coverage, fees or policies. Built with the Qdrant SDK, the
OpenAI-compatible 4Geeks LLM gateway and FastAPI, with no orchestration framework.

| Piece | Where |
|---|---|
| Source corpus (4 docs from `00-general-contexts/healthcore/`) | `docs/company-knowledge-base/` |
| `setup()`, `embed()`, chunking | `data/process/rag.py` |
| `retrieve()`, `generate_answer()`, `query()` | `data/pipelines/rag.py` |
| `POST /knowledge/query` | `services/api/routers/knowledge.py` |
| Coordinator UI | `uis/backoffice/app/(app)/knowledge/page.tsx` (Nav → "Asistente") |
| Unit tests | `tests/pipelines/test_rag.py`, `services/api/tests/test_knowledge.py` |
| Retrieval eval | `data/eval/test-queries.json`, `data/eval/run_eval.py`, `data/eval/rag_eval_results.json` |

---

## 1. RAG process

```mermaid
flowchart LR
  DOCS[docs/company-knowledge-base/*.en.md] --> SETUP["setup()"]
  SETUP --> CHUNK[14 semantic chunks]
  CHUNK --> EMB1["embed(title — section + text)"]
  EMB1 --> QD[(Qdrant healthcore_knowledge)]
  UI[Backoffice /knowledge] -->|POST question| API[POST /knowledge/query]
  API --> Q["query()"]
  Q --> RET["retrieve()"]
  RET --> EMB2["embed(question)"]
  EMB2 --> QD
  QD -->|top-k ≥ min_score, payload dicts| RET
  RET --> GEN["generate_answer()"]
  GEN --> LLM[Generation model]
  LLM -->|answer string| API --> UI
```

**Indexing (offline, `uv run python -m data.process.rag`)**

1. `setup()` reads the four BRIEFING documents from `docs/company-knowledge-base/`
   (`healthcore-insurance-coverage.en.md`, `-appointment-policy`, `-referral-process`,
   `-new-patient-checklist`).
2. Each document is split into semantic chunks (section 2).
3. Each chunk is embedded with `embed()` and upserted into the Qdrant collection
   **`healthcore_knowledge`** with the BRIEFING payload:
   `company="healthcore"`, `source_document` (`insurance-coverage | appointment-policy |
   referral-process | new-patient-checklist`), `section`, `language="en"`, `chunk_index`,
   `text`. I also store `document_title` so the prompt and the answer can cite the
   document by its human name.
4. **Idempotency: clear-and-reload + deterministic ids.** Every run drops and recreates
   the collection, and each point id is a UUIDv5 of `source_document:chunk_index`.
   Re-running never duplicates points, and a chunk removed from a document doesn't
   survive as a stale vector. With 14 chunks a full reload takes a few seconds, so
   incremental upserts aren't worth the complexity.

**Answering (online)**

5. The UI sends `{ "question": "..." }` to `POST /knowledge/query` (JWT required, like
   the rest of the backoffice).
6. The router only calls `query()` from `data/pipelines/rag.py`. No retrieval or
   generation code is duplicated in `services/`.
7. `query(question)` = `generate_answer(question, retrieve(question))`.
8. `retrieve()` embeds the question with the same `embed()`, asks Qdrant for the top
   `k=5` neighbours (cosine), **drops every hit below `min_score`**, and returns plain
   payload dicts. It can return fewer than 5, or none.
9. `generate_answer()` builds the prompt (system rules + labelled context blocks
   `[n] Document title > Section`) and calls the **generation** model. If nothing passed
   the threshold, the context block says `NO RELEVANT CONTEXT WAS FOUND IN THE KNOWLEDGE
   BASE.` and the model is instructed to say the knowledge base doesn't have that
   information. It still answers through the model, never with a canned string or raw
   chunks.
10. The API returns `{ "answer": "..." }` only. The response schema has no field for
    chunks, ids or scores, so they can't leak; they're only logged at DEBUG level on the
    server.

`retrieve()` and `generate_answer()` are separate on purpose: the LangGraph agent of the
next project will call them as two nodes without re-running retrieval.

### Prompt: voice and business rules

The system prompt (`SYSTEM_PROMPT` in `data/pipelines/rag.py`) sets the voice from the
BRIEFING ("the clinic's best service salesperson": clear, warm, direct, for a
coordinator who is with a patient) and turns each BRIEFING constraint into a rule:

| BRIEFING constraint | Prompt rule |
|---|---|
| Faithfulness: coverage, fees, timeframes must match the chunks | Use only the context; copy every fee, %, insurer and timeframe exactly, no rounding or currency conversion |
| Unlisted insurer → verify with billing | Never confirm or deny; say it must be verified with the billing team (Tom Callahan) |
| Coverage questions without a country → distinguish US / UK | Answer separately for the United States and the United Kingdom |
| No-show fees never apply to Medicare/Medicaid | Never say or imply they will be charged |
| Nothing above the threshold → say so | Say the knowledge base doesn't have it; don't guess |
| No PHI | Never ask for, repeat or invent patient data; the UI also tells coordinators not to type patient details, and the question is never sent to telemetry |
| Traceable answers | End with `Source:` + the document and section titles used |

Generation runs at `temperature=0.1` so the same question gets the same facts.

---

## 2. Chunking strategy

**Strategy: one chunk per paragraph block of the source = one rule group.** No fixed
character size, no overlap.

The four documents are short (≈ 0.9–1.2 KB each) and written as policy blocks separated
by blank lines. Each block is already a self-contained semantic unit: a labelled list
(`Cancellation policy:` + its bullets), a numbered procedure, or a single rule
paragraph. Splitting by block keeps every rule together with its conditions and
exceptions, e.g. the 50 USD / 40 GBP late-cancellation fee and the **Medicare/Medicaid
exception** stay in the same chunk, so the model can never see the fee without the
exception.

Rules in `chunk_document()`:

1. `# Title` becomes `document_title` (payload), not a chunk.
2. Hard-wrapped lines are re-joined. A new logical line only starts at a list item
   (`- ` / `1. `), so no bullet or step is split.
3. A block that is only a lead-in sentence ending in `:` ("…the standard process is:",
   "HealthCore accepts different coverage types depending on the country:") is glued to
   the block it introduces, so a list never loses the condition that frames it.
4. `section` = the block's own label (`Cancellation policy`, `United Kingdom (London and
   Manchester)`, `Target completed-referral time`), otherwise the first words of the
   lead-in or paragraph.
5. Blocks are never split further.

Result: **14 chunks** (every document gives ≥ 3, as the BRIEFING requires), 131–546
characters each (≈ 30–120 tokens).

| `source_document` | Chunks | Sections |
|---|---|---|
| `insurance-coverage` | 3 | United States (Texas, Florida, Georgia) · United Kingdom (London and Manchester) · unlisted insurer → billing |
| `appointment-policy` | 4 | Booking appointments · Cancellation policy · Automated reminders · 3 no-shows in 6 months |
| `referral-process` | 4 | Standard 4-step process · Target completed-referral time · 5-business-day escalation · Out-of-network referrals |
| `new-patient-checklist` | 3 | Before the first appointment (4 steps incl. HIPAA / UK GDPR consent) · Documents to bring · Missing medical history form |

Why not the alternatives: fixed 500-character splits would cut the cancellation list or
the NHS quota rule mid-condition; whole-document vectors would be too coarse (one
"appointment policy" vector can't rank the reminder rule above the fee rule); and
heading-level splitting doesn't apply because the source files have only an H1.

---

## 3. Embedding practices

| | Value |
|---|---|
| Gateway | 4Geeks LLM gateway, `https://llm.4geeks.ai/v1` (OpenAI-compatible), student key in `.env` (`GEEKS_LLM_API_KEY`, never committed) |
| Embeddings model (`embed()`) | `EMBEDDING_MODEL` = **`online/openrouter/perplexity/pplx-embed-v1-0.6b`** (4Geeks-provided; the only embeddings model on the student gateway) |
| Generation model (`generate_answer()`) | `GENERATION_MODEL` = **`online/openrouter/openai/gpt-6-luna`** (4Geeks-provided chat model; `online/openrouter/deepseek/deepseek-v4-flash` also works as a drop-in) |
| Vector dimension | **1024** (read from the first embedding in `setup()`, so the collection always matches the model) |
| Qdrant distance | Cosine |
| `k` | 5 at query time (3 for the Recall@3 eval) |
| `min_score` | **0.30** (`RAG_MIN_SCORE`) |

The two model ids are different and configured separately: `embed()` only ever calls
`/embeddings` with `EMBEDDING_MODEL`, and `generate_answer()` only ever calls
`/chat/completions` with `GENERATION_MODEL`.

**Same `embed()` at index and query time.** There is one `embed()` function. It applies
the same normalisation to every input (collapse whitespace) and nothing else: no
lower-casing, no stop-word removal, because the embedding model handles raw text better.
At index time the input is `"{document title} — {section}\n{chunk text}"`: the heading
gives short chunks the vocabulary of their topic (a 131-character rule about "an insurer
not listed here" is easier to find for "is Kaiser covered?" when it carries "Accepted
Insurance Coverage"). The payload `text` stays the clean chunk body that goes into the
prompt.

### Similarity threshold (`min_score`)

`top-k` alone always returns k chunks, even for "What is the capital of France?". So
`retrieve()` drops every hit whose cosine similarity is below **`min_score = 0.30`**.

How I tuned it (`uv run python -m data.eval.run_eval`, results in
`data/eval/rag_eval_results.json`):

- I measured the score of the **correct** chunk for the 17 in-domain eval questions,
  and the **top-1** score of 5 off-topic control questions (capital of France, pizza,
  laptop password, weather, World Cup).
- Correct chunks scored **0.369 – 0.771** (median 0.626). Off-topic questions never
  passed **0.240** (min −0.020).
- The sweep:

| `min_score` | correct chunk kept (Recall@3) | off-topic fully rejected |
|---|---|---|
| 0.20 | 100% | 80% |
| 0.25 | 100% | 100% |
| **0.30** | **100%** | **100%** |
| 0.35 | 100% | 100% |
| 0.40 | 88% | 100% |
| 0.50 | 76% | 100% |

- **0.30** sits roughly halfway between the highest off-topic score (0.24) and the
  weakest correct chunk (0.369, "Can a patient without insurance get a discount?"),
  leaving a margin on both sides. 0.40 would already start throwing away correct
  context; 0.20 lets one off-topic question through.

Scores from this model are on its own scale (its raw vectors aren't unit-length;
Qdrant's cosine distance normalises them). If `EMBEDDING_MODEL` changes, re-run the eval
and re-tune `RAG_MIN_SCORE`; it's an env var, not a code change.

---

## 4. Retrieval eval (Recall@3)

`data/eval/test-queries.json` has **17 questions covering all four documents** (4
insurance, 5 appointment, 4 referral, 4 new-patient). Each one records the chunk that
contains the answer (`source_document` + `chunk_index`). A question is a hit when that
chunk is in the top 3 of `retrieve(question, k=3)`. The questions are paraphrased on
purpose ("missed three appointments recently" vs. the source's "3 no-shows in the last
6 months") so the eval doesn't just reward word overlap.

**Result: Recall@3 = 17/17 = 100%** (BRIEFING target ≥ 80%). 15 questions got the
correct chunk at rank 1. Two got it at rank 2, and in both the chunk ranked first was
from the same document and also relevant ("What do I need to bring…?" ranks the
pre-appointment checklist first, then the "documents to bring" list).

End-to-end checks with the generation model (`--answers`, plus manual runs):

| Question | Behaviour |
|---|---|
| Is there a charge for cancelling 12 hours in advance? | 50 USD / 40 GBP for private-pay patients, and states Medicare/Medicaid aren't charged. Cites *Cancellation policy* |
| Do you accept Kaiser Permanente? | Doesn't confirm; says billing (Tom Callahan) must verify, separated by US / UK |
| Which insurance do you accept? (no country) | Separate US and UK answers with the exact insurers |
| A Medicaid patient didn't show up. How much do we charge? | Not charged; the incident is logged |
| ¿Qué tiene que traer un paciente nuevo…? | Answers in Spanish from the English documents |
| What is the capital of France? | 0 chunks above 0.30 → "The knowledge base doesn't have that information." |

---

## 5. How to run it

```bash
cp .env.example .env              # add GEEKS_LLM_API_KEY and the two model ids
docker compose up -d qdrant       # or the whole stack: docker compose up
uv sync
uv run python -m data.process.rag             # setup(): index the 4 documents
uv run python -m data.eval.run_eval           # Recall@3 + threshold sweep
uv run python -m pytest tests/pipelines/test_rag.py
```

Without Docker: `uv run python -m data.eval.run_eval --in-memory` runs Qdrant inside the
process. In `docker compose`, the API container gets `./data` and `./docs` mounted
read-only at `/repo` (`REPO_ROOT=/repo`) and reaches Qdrant at `http://qdrant:6333`.
Index once from the host with `uv run python -m data.process.rag` (the Qdrant port is
published on 6333) and the data persists in the `qdrant_data` volume.
