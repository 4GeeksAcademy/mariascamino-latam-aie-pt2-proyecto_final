"""Run the agent eval questions ONCE against the real models and services and save their traces.

    # API running (incidents + inventory seeded), a valid user token for inventory:
    AGENT_INTERNAL_API_URL=http://127.0.0.1:8000 AGENT_API_TOKEN=<jwt> \
      uv run python -m services.agent.record_eval_traces            # Qdrant in memory
    uv run python -m services.agent.record_eval_traces --qdrant     # use QDRANT_URL

Writes tests/pipelines/fixtures/agent_eval_traces.json. The evals in
tests/pipelines/test_agent_evals.py read that file, so they check the trace and
the answer of a real run without calling the models each time. Re-record when
the graph, the prompt, the models or the knowledge base change.
Needs GEEKS_LLM_API_KEY. The "incident service down" case points the tools at
a closed port on purpose, to record the real fallback path.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "pipelines" / "fixtures" / "agent_eval_traces.json"

EVAL_CASES = [
    {"id": "cancel_12h", "question": "Is there a charge for cancelling 12 hours in advance?"},
    {"id": "medicaid_georgia", "question": "Do you accept Medicaid at our Georgia clinics?"},
    {"id": "unlisted_insurer", "question": "A patient has Kaiser Permanente. Can I confirm they're covered?"},
    {"id": "first_appointment", "question": "What does a new patient need to bring to their first appointment?"},
    {"id": "referral_escalation",
     "question": "A patient has had no specialist appointment options 6 business days after the referral. What do I do?"},
    {"id": "off_topic", "question": "What is the capital of France?"},
    {"id": "empty_question", "question": "   "},
    # ---- Part 2: live tools ------------------------------------------------
    {"id": "ticket_status", "question": "What's the status of ticket 2?"},
    {"id": "ticket_search", "question": "How many billing error incidents are still open right now?"},
    {"id": "inventory_stock", "question": "Do we have nitrile gloves in stock?"},
    {"id": "inventory_out_of_stock", "question": "How many rapid strep test kits do we have left?"},
    {"id": "ticket_and_policy",
     "question": "Ticket 6 is about a patient billed for a visit their plan should cover. "
                 "What's the ticket's status, and do we accept Medicaid at our Georgia clinics?"},
    {"id": "ticket_not_found", "question": "Can you check ticket 99999 for me?"},
    {"id": "ticket_service_down", "question": "What's the status of ticket 2?", "api_url": "http://127.0.0.1:9"},
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--qdrant", action="store_true", help="use the Qdrant at QDRANT_URL instead of in-memory")
    args = parser.parse_args()
    if not args.qdrant:
        os.environ["QDRANT_URL"] = ":memory:"

    from langgraph.checkpoint.memory import InMemorySaver

    from data.pipelines import rag
    from data.process.rag import EMBEDDING_MODEL, setup

    from .graph import build_graph, run_agent
    from .tools import http
    from .tracing import TraceStore

    if not args.qdrant:
        print(f"setup(): {setup()} chunks indexed (in-memory Qdrant)")

    agent = build_graph(InMemorySaver())
    store = TraceStore()
    recorded = []
    real_url = http.INTERNAL_API_URL
    for case in EVAL_CASES:
        http.INTERNAL_API_URL = case.get("api_url", real_url)
        result = run_agent(case["question"], agent=agent, store=store)
        trace = store.get(result.run_id)
        recorded.append({"case_id": case["id"], **trace})
        print(f"- {case['id']:20} {trace['status']:13} sources=[{trace['sources_used']}]  {trace['route']}")
    http.INTERNAL_API_URL = real_url

    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps({
        "embedding_model": EMBEDDING_MODEL,
        "generation_model": rag.GENERATION_MODEL,
        "min_score": rag.DEFAULT_MIN_SCORE,
        "tool_timeout_seconds": http.TOOL_TIMEOUT_SECONDS,
        "traces": recorded,
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {FIXTURE.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
