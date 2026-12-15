"""Run the agent eval questions ONCE against the real models and save their traces.

    uv run python -m services.agent.record_eval_traces            # Qdrant in memory
    uv run python -m services.agent.record_eval_traces --qdrant   # use QDRANT_URL

Writes tests/pipelines/fixtures/agent_eval_traces.json. The evals in
tests/pipelines/test_agent_evals.py read that file, so they check the trace and
the answer of a real run without calling the models each time. Re-record when
the graph, the prompt, the models or the knowledge base change.
Needs GEEKS_LLM_API_KEY.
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
    from .tracing import TraceStore

    if not args.qdrant:
        print(f"setup(): {setup()} chunks indexed (in-memory Qdrant)")

    agent = build_graph(InMemorySaver())
    store = TraceStore()
    recorded = []
    for case in EVAL_CASES:
        result = run_agent(case["question"], agent=agent, store=store)
        trace = store.get(result.run_id)
        recorded.append({"case_id": case["id"], **trace})
        print(f"- {case['id']:20} {trace['status']:10} {trace['route']}")

    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps({
        "embedding_model": EMBEDDING_MODEL,
        "generation_model": rag.GENERATION_MODEL,
        "min_score": rag.DEFAULT_MIN_SCORE,
        "traces": recorded,
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Saved {FIXTURE.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
