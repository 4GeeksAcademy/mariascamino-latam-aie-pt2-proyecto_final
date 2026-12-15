"use client";

/**
 * app/(app)/knowledge/page.tsx — Patient coordinator assistant (Milestone 7, RAG).
 *
 * A coordinator types a question about insurance, appointments, referrals or
 * new-patient paperwork and gets an answer generated from the HealthCore
 * knowledge base. Data source: POST /agent/query, the LangGraph agent (lib/knowledge.ts).
 *
 * States: idle -> loading (button disabled) -> answer | error.
 * An error is always shown as an error card, never as an empty answer.
 * The question text is never sent to telemetry (it could contain patient data).
 */

import { FormEvent, useState } from "react";

import ErrorState from "../../../components/LazyErrorState";
import { getErrorMessage } from "../../../lib/api";
import { askKnowledgeBase } from "../../../lib/knowledge";

const EXAMPLES = [
  "Is there a charge for cancelling 12 hours in advance?",
  "What do I need to bring to my first appointment?",
  "Do you accept Medicaid in Georgia?",
  "How long does an internal referral take?",
];

type Exchange = { question: string; answer: string };

export default function KnowledgePage() {
  const [question, setQuestion] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<Exchange | null>(null);
  const [lastAsked, setLastAsked] = useState("");

  async function ask(text: string) {
    const trimmed = text.trim();
    if (trimmed.length < 3) {
      setError("Please write a question.");
      return;
    }
    setLoading(true);
    setError(null);
    setResult(null);
    setLastAsked(trimmed);
    try {
      const { answer } = await askKnowledgeBase(trimmed);
      setResult({ question: trimmed, answer });
    } catch (err) {
      setError(getErrorMessage(err, "We couldn't get an answer. Please try again."));
    } finally {
      setLoading(false);
    }
  }

  function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    void ask(question);
  }

  return (
    <div className="mx-auto max-w-3xl">
      <h1 className="mb-1 text-2xl font-semibold text-slate-900">Coordinator assistant</h1>
      <p className="mb-6 text-sm text-slate-500">
        Ask about insurance coverage, appointments and cancellations, internal referrals or what a
        new patient needs. Answers come only from HealthCore&apos;s policy documents. Don&apos;t
        include patient names or medical details in your question.
      </p>

      <form onSubmit={handleSubmit} className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
        <label htmlFor="question" className="mb-1 block text-sm font-medium text-slate-700">
          Your question
        </label>
        <textarea
          id="question"
          rows={3}
          maxLength={1000}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              if (!loading) void ask(question);
            }
          }}
          placeholder="e.g. Is there a charge for cancelling 12 hours in advance?"
          className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-slate-500 focus:outline-none"
        />
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button
            type="submit"
            disabled={loading || question.trim().length < 3}
            className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {loading ? "Looking it up…" : "Ask"}
          </button>
          <span className="text-xs text-slate-400">Enter to send · Shift+Enter for a new line</span>
        </div>

        <div className="mt-4 flex flex-wrap gap-2">
          {EXAMPLES.map((example) => (
            <button
              key={example}
              type="button"
              disabled={loading}
              onClick={() => {
                setQuestion(example);
                void ask(example);
              }}
              className="rounded-full border border-slate-200 bg-slate-50 px-3 py-1 text-xs text-slate-600 hover:bg-slate-100 disabled:opacity-50"
            >
              {example}
            </button>
          ))}
        </div>
      </form>

      <section aria-live="polite" className="mt-6">
        {loading && (
          <div className="animate-pulse rounded-lg border border-slate-200 bg-white p-5">
            <div className="mb-3 h-3 w-1/3 rounded bg-slate-200" />
            <div className="mb-2 h-3 w-full rounded bg-slate-200" />
            <div className="h-3 w-5/6 rounded bg-slate-200" />
          </div>
        )}

        {error && !loading && (
          <ErrorState
            title="We couldn't get an answer"
            message={error}
            onRetry={lastAsked ? () => void ask(lastAsked) : undefined}
            retryLabel="Try again"
            showHome={false}
            supportText="If it keeps failing, contact the HealthCore Digital team."
          />
        )}

        {result && !loading && (
          <article className="rounded-lg border border-slate-200 bg-white p-5 shadow-sm">
            <p className="mb-2 text-xs font-medium uppercase tracking-wide text-slate-400">
              {result.question}
            </p>
            <div className="whitespace-pre-wrap text-sm leading-relaxed text-slate-800">{result.answer}</div>
          </article>
        )}
      </section>
    </div>
  );
}
