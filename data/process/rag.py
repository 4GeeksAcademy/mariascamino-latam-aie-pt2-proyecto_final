"""HealthCore knowledge base — chunking, embeddings and indexing (Milestone 7).

Two of the four RAG entry points live here:

- ``setup()``  reads ``docs/company-knowledge-base/``, splits every document into
  semantic chunks and (re)loads them into the Qdrant collection
  ``healthcore_knowledge`` (name from healthcore-BRIEFING).
- ``embed()``  turns ONE text into a vector with the dedicated embeddings model.
  The same function is used for chunks at index time and for the user's
  question at query time (``data/pipelines/rag.py``).

Configuration comes from environment variables (see ``.env.example``):

    GEEKS_LLM_API_KEY   4Geeks LLM gateway key (never committed)
    LLM_BASE_URL        default https://llm.4geeks.ai/v1
    EMBEDDING_MODEL     embeddings model id   (must differ from GENERATION_MODEL)
    QDRANT_URL          default http://localhost:6333 (":memory:" = in-process, for evals)

Run it:  ``uv run python -m data.process.rag``
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

try:  # optional: load the root .env when running scripts locally
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Constants from healthcore-BRIEFING (Milestone 7)
# --------------------------------------------------------------------------- #
COMPANY = "healthcore"
COLLECTION_NAME = "healthcore_knowledge"
LANGUAGE = "en"

REPO_ROOT = Path(os.getenv("REPO_ROOT", Path(__file__).resolve().parents[2]))
KNOWLEDGE_BASE_DIR = REPO_ROOT / "docs" / "company-knowledge-base"

# File name -> source_document enum from the BRIEFING payload schema.
SOURCE_DOCUMENTS = {
    "healthcore-insurance-coverage.en.md": "insurance-coverage",
    "healthcore-appointment-policy.en.md": "appointment-policy",
    "healthcore-referral-process.en.md": "referral-process",
    "healthcore-new-patient-checklist.en.md": "new-patient-checklist",
}

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://llm.4geeks.ai/v1")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "online/openrouter/perplexity/pplx-embed-v1-0.6b")
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")

# Fixed namespace so point ids are deterministic across runs and machines.
_POINT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, f"https://healthcore.example/{COLLECTION_NAME}")


# --------------------------------------------------------------------------- #
# Clients (created lazily, so importing this module never needs a network)
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def get_qdrant_client():
    """Shared Qdrant client. ``QDRANT_URL=":memory:"`` runs Qdrant in-process."""
    from qdrant_client import QdrantClient

    if QDRANT_URL == ":memory:":
        return QdrantClient(location=":memory:")
    return QdrantClient(url=QDRANT_URL, api_key=os.getenv("QDRANT_API_KEY") or None)


@lru_cache(maxsize=1)
def get_llm_client():
    """OpenAI-compatible client pointed at the 4Geeks LLM gateway."""
    from openai import OpenAI

    api_key = os.getenv("GEEKS_LLM_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEEKS_LLM_API_KEY is not set. Generate a key in 4Geeks "
            "(My Profile > Resources > LLM API Keys) and put it in .env."
        )
    # Bounded wait: a slow gateway call fails after LLM_TIMEOUT_SECONDS instead of
    # hanging the request (an agent trace once showed a 62.7 s generation call).
    return OpenAI(
        api_key=api_key,
        base_url=LLM_BASE_URL,
        timeout=float(os.getenv("LLM_TIMEOUT_SECONDS", "30")),
        max_retries=1,
    )


# --------------------------------------------------------------------------- #
# Chunking
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Chunk:
    source_document: str
    document_title: str
    section: str
    chunk_index: int
    text: str

    @property
    def point_id(self) -> str:
        """Deterministic id: same document + position -> same Qdrant point."""
        return str(uuid.uuid5(_POINT_NAMESPACE, f"{self.source_document}:{self.chunk_index}"))

    @property
    def embedding_input(self) -> str:
        """Text that is embedded: the body plus its document/section heading.

        The heading gives short chunks the vocabulary of their topic
        (e.g. "cancellation", "insurance") without changing ``text``, which
        is what the generation prompt receives.
        """
        return f"{self.document_title} — {self.section}\n{self.text}"

    def payload(self) -> dict:
        return {
            "company": COMPANY,
            "source_document": self.source_document,
            "document_title": self.document_title,
            "section": self.section,
            "language": LANGUAGE,
            "chunk_index": self.chunk_index,
            "text": self.text,
        }


_LIST_ITEM = re.compile(r"^(\s*)(-|\d+\.)\s+")
_INLINE_LABEL = re.compile(r"^([A-Z][^.:]{2,60}):\s+\S")


def _logical_lines(block: str) -> list[str]:
    """Undo the hard wrapping: continuation lines are glued to the line above.

    A new logical line starts only at a list item ("- ..." or "1. ...") or at
    the first line of the block, so a bullet or numbered step is never split.
    """
    lines: list[str] = []
    for raw in block.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if not lines or _LIST_ITEM.match(stripped):
            lines.append(stripped)
        else:
            lines[-1] = f"{lines[-1]} {stripped}"
    return lines


def _short_title(sentence: str, max_words: int = 9) -> str:
    """Section name for a paragraph without a label: its first words."""
    first = re.split(r"(?<=[.;,])\s", sentence, maxsplit=1)[0].rstrip(".;:,")
    words = first.split()
    return " ".join(words[:max_words]) + ("…" if len(words) > max_words else "")


def chunk_document(markdown: str, source_document: str) -> list[Chunk]:
    """Split one knowledge-base document into self-contained semantic chunks.

    Semantic unit = one paragraph block of the source (blocks are separated by
    a blank line). In these policy documents each block is one rule group:
    a labelled list ("Cancellation policy:" + its bullets), a numbered
    procedure, or a standalone rule paragraph. Rules:

    1. ``# Title`` is the document title (kept in the payload, not a chunk).
    2. A block that is only a lead-in sentence ending in ":" ("...the standard
       process is:") has no content of its own, so it is glued to the block
       that follows it - the list it introduces stays with its condition.
    3. The section name is the block's own label ("Cancellation policy",
       "Target completed-referral time"); otherwise the first words of the
       lead-in sentence or of the paragraph.
    4. Blocks are never split further, so no bullet, step or condition is cut.
    """
    title = ""
    blocks: list[list[str]] = []
    for raw_block in re.split(r"\n\s*\n", markdown.strip()):
        lines = _logical_lines(raw_block)
        if not lines:
            continue
        if lines[0].startswith("# "):
            title = lines[0][2:].strip()
            lines = lines[1:]
            if not lines:
                continue
        blocks.append(lines)

    chunks: list[Chunk] = []
    lead_in: str | None = None
    for lines in blocks:
        is_lead_in_only = len(lines) == 1 and lines[0].endswith(":")
        if is_lead_in_only:
            lead_in = f"{lead_in} {lines[0]}" if lead_in else lines[0]
            continue

        if lines[0].endswith(":") and len(lines) > 1:
            section = lines[0].rstrip(":")  # labelled list: "Cancellation policy:"
        elif match := _INLINE_LABEL.match(lines[0]):
            section = match.group(1)  # "Automated reminders: the system..."
        elif lead_in:
            section = _short_title(lead_in, max_words=12)  # "...the standard process is:"
        else:
            section = _short_title(lines[0])
        if lead_in:
            lines = [lead_in, *lines]
            lead_in = None

        chunks.append(
            Chunk(
                source_document=source_document,
                document_title=title,
                section=section,
                chunk_index=len(chunks),
                text="\n".join(lines),
            )
        )

    if lead_in and chunks:  # trailing lead-in: keep it with the last chunk
        last = chunks[-1]
        chunks[-1] = Chunk(last.source_document, last.document_title, last.section,
                           last.chunk_index, f"{last.text}\n{lead_in}")
    return chunks


def load_chunks(kb_dir: Path = KNOWLEDGE_BASE_DIR) -> list[Chunk]:
    """Read every BRIEFING source document and return all its chunks."""
    chunks: list[Chunk] = []
    for file_name, source_document in SOURCE_DOCUMENTS.items():
        path = kb_dir / file_name
        if not path.exists():
            raise FileNotFoundError(
                f"Missing knowledge-base document {path}. Copy it from "
                "ai-engineering-syllabus/content/contexts/00-general-contexts/healthcore/."
            )
        chunks.extend(chunk_document(path.read_text(encoding="utf-8"), source_document))
    return chunks


# --------------------------------------------------------------------------- #
# embed()
# --------------------------------------------------------------------------- #
def embed(text: str) -> list[float]:
    """Vector for ONE text using the dedicated embeddings model.

    Light normalisation only (collapse whitespace) so that index-time and
    query-time inputs are treated exactly the same way.
    """
    clean = " ".join(text.split())
    if not clean:
        raise ValueError("Cannot embed an empty text.")
    # Embeddings normally answer in ~0.3 s: a tighter limit than generation's
    # (an agent trace showed one embeddings call stuck for 30 s before its retry).
    client = get_llm_client().with_options(timeout=float(os.getenv("EMBED_TIMEOUT_SECONDS", "10")))
    response = client.embeddings.create(model=EMBEDDING_MODEL, input=clean)
    return list(response.data[0].embedding)


# --------------------------------------------------------------------------- #
# setup()
# --------------------------------------------------------------------------- #
def setup(kb_dir: Path = KNOWLEDGE_BASE_DIR) -> int:
    """Chunk the knowledge base and (re)load it into ``healthcore_knowledge``.

    Idempotency strategy: **clear-and-reload**. The collection is dropped and
    recreated on every run, and every point gets a deterministic UUIDv5 id
    (``source_document:chunk_index``). Re-running never duplicates points, and
    chunks removed from a document don't linger as stale vectors.

    Returns the number of chunks indexed.
    """
    from qdrant_client.models import Distance, PointStruct, VectorParams

    chunks = load_chunks(kb_dir)
    vectors = [embed(chunk.embedding_input) for chunk in chunks]
    dimension = len(vectors[0])

    client = get_qdrant_client()
    if client.collection_exists(COLLECTION_NAME):
        client.delete_collection(COLLECTION_NAME)
    client.create_collection(
        collection_name=COLLECTION_NAME,
        vectors_config=VectorParams(size=dimension, distance=Distance.COSINE),
    )
    client.upsert(
        collection_name=COLLECTION_NAME,
        points=[
            PointStruct(id=chunk.point_id, vector=vector, payload=chunk.payload())
            for chunk, vector in zip(chunks, vectors)
        ],
        wait=True,
    )
    logger.info("Indexed %d chunks (dim=%d) into %s", len(chunks), dimension, COLLECTION_NAME)
    return len(chunks)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    total = setup()
    count = get_qdrant_client().count(COLLECTION_NAME, exact=True).count
    print(f"Collection '{COLLECTION_NAME}': {count} points ({total} chunks indexed)")
