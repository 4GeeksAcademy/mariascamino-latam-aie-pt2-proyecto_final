/**
 * lib/knowledge.ts — API helper for the coordinator assistant.
 *
 * POST /agent/query  { question }  ->  { answer, run_id }
 * Goes through the LangGraph agent (receive -> retrieve -> generate), so every
 * question leaves a trace an admin can inspect (GET /agent/runs/{run_id}).
 * The plain RAG endpoint POST /knowledge/query still exists alongside it.
 * The API never returns chunks or similarity scores.
 */

import { requestJson } from "./api";

export interface KnowledgeAnswer {
  answer: string;
  run_id: string;
}

export async function askKnowledgeBase(question: string): Promise<KnowledgeAnswer> {
  return requestJson<KnowledgeAnswer>("/agent/query", {
    method: "POST",
    body: JSON.stringify({ question }),
  });
}
