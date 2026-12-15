/**
 * lib/knowledge.ts — API helper for the knowledge-base assistant (Milestone 7, RAG).
 *
 * POST /knowledge/query  { question }  ->  { answer }
 * The API only ever returns the model-generated answer (no chunks, no scores).
 */

import { requestJson } from "./api";

export interface KnowledgeAnswer {
  answer: string;
}

export async function askKnowledgeBase(question: string): Promise<KnowledgeAnswer> {
  return requestJson<KnowledgeAnswer>("/knowledge/query", {
    method: "POST",
    body: JSON.stringify({ question }),
  });
}
