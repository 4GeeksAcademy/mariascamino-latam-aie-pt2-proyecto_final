"""Retrieval eval for the HealthCore knowledge base: Recall@3 + min_score calibration.

    # against the Qdrant from docker compose (indexes it first with setup()):
    uv run python -m data.eval.run_eval
    # without Docker: Qdrant runs in-process, in memory
    uv run python -m data.eval.run_eval --in-memory
    # also generate answers for a few questions (calls the generation model)
    uv run python -m data.eval.run_eval --in-memory --answers

Writes data/eval/rag_eval_results.json. Needs GEEKS_LLM_API_KEY (embeddings).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
QUERIES_FILE = EVAL_DIR / "test-queries.json"
RESULTS_FILE = EVAL_DIR / "rag_eval_results.json"
K = 3
TARGET_RECALL = 0.80
CANDIDATE_THRESHOLDS = [round(0.20 + 0.05 * i, 2) for i in range(11)]  # 0.20 .. 0.70

DEMO_QUESTIONS = [
    "Is there a charge for cancelling 12 hours in advance?",
    "What do I need to bring to my first appointment?",
    "Do you accept Kaiser Permanente?",
    "What is the capital of France?",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--in-memory", action="store_true", help="run Qdrant in-process (no Docker)")
    parser.add_argument("--answers", action="store_true", help="also print generated answers for demo questions")
    parser.add_argument("--skip-setup", action="store_true", help="reuse the existing collection")
    args = parser.parse_args()

    if args.in_memory:
        os.environ["QDRANT_URL"] = ":memory:"  # must be set before importing the pipeline

    from data.pipelines import rag as pipeline
    from data.process import rag as process

    if not args.skip_setup or args.in_memory:
        n = process.setup()
        print(f"setup(): {n} chunks indexed into '{process.COLLECTION_NAME}'")
    count = process.get_qdrant_client().count(process.COLLECTION_NAME, exact=True).count

    spec = json.loads(QUERIES_FILE.read_text(encoding="utf-8"))
    rows = []
    for item in spec["queries"]:
        top = pipeline.retrieve(item["question"], k=K, min_score=-1.0)
        expected = {(e["source_document"], e["chunk_index"]) for e in item["expected"]}
        got = [(h["source_document"], h["chunk_index"]) for h in top]
        rank = next((i + 1 for i, key in enumerate(got) if key in expected), None)
        best_expected = max((h["score"] for h in top if (h["source_document"], h["chunk_index"]) in expected), default=None)
        rows.append({
            "id": item["id"], "question": item["question"], "hit": rank is not None, "rank": rank,
            "top1_score": round(top[0]["score"], 4) if top else None,
            "expected_score": round(best_expected, 4) if best_expected is not None else None,
            "top3": [{"source_document": d, "chunk_index": c, "score": round(h["score"], 4)}
                     for (d, c), h in zip(got, top)],
        })

    off_rows = []
    for item in spec["off_topic"]:
        top = pipeline.retrieve(item["question"], k=1, min_score=-1.0)
        off_rows.append({"id": item["id"], "question": item["question"],
                         "top1_score": round(top[0]["score"], 4) if top else None})

    hits = sum(r["hit"] for r in rows)
    recall = hits / len(rows)

    print(f"\nRecall@{K}: {hits}/{len(rows)} = {recall:.0%}  (target >= {TARGET_RECALL:.0%})")
    for r in rows:
        mark = f"rank {r['rank']}" if r["hit"] else "MISS  "
        print(f"  {r['id']:6} {mark}  correct-chunk score={r['expected_score']}  top1={r['top1_score']}  {r['question']}")

    in_scores = [r["expected_score"] for r in rows if r["expected_score"] is not None]
    off_scores = [r["top1_score"] for r in off_rows]
    print("\nScores of the correct chunk (in-domain):",
          f"min={min(in_scores):.3f} median={statistics.median(in_scores):.3f} max={max(in_scores):.3f}")
    print("Top-1 score of off-topic questions:     ",
          f"min={min(off_scores):.3f} max={max(off_scores):.3f}")

    print("\nThreshold sweep (correct chunk kept / off-topic fully rejected):")
    sweep = []
    for t in CANDIDATE_THRESHOLDS:
        kept = sum(r["hit"] and r["expected_score"] >= t for r in rows) / len(rows)
        rejected = sum(s < t for s in off_scores) / len(off_scores)
        sweep.append({"min_score": t, "recall_at_3_kept": round(kept, 3), "off_topic_rejected": round(rejected, 3)})
        print(f"  min_score={t:.2f}  recall@3 kept={kept:.0%}  off-topic rejected={rejected:.0%}")

    # Suggest: the highest threshold that still keeps the recall target,
    # with a 0.05 safety margin below the weakest correct chunk if possible.
    ok = [s for s in sweep if s["recall_at_3_kept"] >= TARGET_RECALL and s["off_topic_rejected"] == 1.0]
    suggestion = None
    if ok:
        midpoint = (max(off_scores) + min(in_scores)) / 2
        suggestion = min(ok, key=lambda s: abs(s["min_score"] - midpoint))["min_score"]
        print(f"\nSuggested min_score: {suggestion:.2f} (between max off-topic {max(off_scores):.3f} "
              f"and weakest correct chunk {min(in_scores):.3f})")
    else:
        print("\nNo threshold both keeps the recall target and rejects every off-topic question.")

    answers = []
    if args.answers:
        print(f"\nGenerated answers (GENERATION_MODEL={pipeline.GENERATION_MODEL}):")
        for question in DEMO_QUESTIONS:
            answer = pipeline.query(question)
            answers.append({"question": question, "answer": answer})
            print(f"\nQ: {question}\nA: {answer}")

    RESULTS_FILE.write_text(json.dumps({
        "collection": process.COLLECTION_NAME,
        "points_in_collection": count,
        "embedding_model": process.EMBEDDING_MODEL,
        "generation_model": pipeline.GENERATION_MODEL,
        "min_score_in_use": pipeline.DEFAULT_MIN_SCORE,
        "k": K,
        "recall_at_3": round(recall, 3),
        "hits": hits,
        "total": len(rows),
        "queries": rows,
        "off_topic": off_rows,
        "threshold_sweep": sweep,
        "suggested_min_score": suggestion,
        "demo_answers": answers,
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nSaved {RESULTS_FILE.relative_to(EVAL_DIR.parents[1])}")
    return 0 if recall >= TARGET_RECALL else 1


if __name__ == "__main__":
    sys.exit(main())
