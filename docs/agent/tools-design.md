# HealthCore coordinator agent — external tools (Part 2)

Part 1's graph could only search the knowledge base, so "what's the status of ticket
482?" had no correct answer. Part 2 gives it two **read-only tools** that query the
services we already built, plus a **router** that decides, from the question alone,
whether to use the knowledge base, a tool, or both.

- **Knowledge (RAG):** stable policies. Indexed once, in `healthcore_knowledge`.
- **Live operational data (tools):** tickets and stock. Read at the moment of the
  question from the incident and inventory services, **never indexed** (an indexed
  ticket goes stale as soon as its status changes).

| Piece | Where |
|---|---|
| Tool contracts (Pydantic) | `services/agent/tools/contracts.py` |
| Read-only HTTP client, 4 s timeout | `services/agent/tools/http.py` |
| `incident_lookup` (required) | `services/agent/tools/incidents.py` |
| `inventory_lookup` (stretch) | `services/agent/tools/inventory.py` |
| Router | `services/agent/router.py` |
| New nodes + `next_step` edges | `services/agent/nodes.py`, `services/agent/graph.py` |
| Offline tests | `tests/pipelines/test_agent_tools.py` |
| Routing / fallback / live-grounding evals | `tests/pipelines/test_agent_routing_evals.py` |
| Example traces | `docs/agent/trace-*.json` |

## Graph

```mermaid
graph TD;
  __start__([START]) --> receive_question
  receive_question -. invalid .-> reject_question
  receive_question -. valid .-> route_question
  route_question -.-> lookup_ticket
  route_question -.-> lookup_inventory
  route_question -.-> retrieve
  lookup_ticket -.-> lookup_inventory
  lookup_ticket -.-> retrieve
  lookup_inventory -.-> retrieve
  route_question & lookup_ticket & lookup_inventory & retrieve -.-> generate_answer
  route_question & lookup_ticket & lookup_inventory & retrieve -.-> tool_fallback_answer
  route_question & lookup_ticket & lookup_inventory & retrieve -.-> no_context_answer
  generate_answer --> __end__([END])
  tool_fallback_answer --> __end__
  no_context_answer --> __end__
  reject_question --> __end__
```

- `route_question` writes a **plan** into the state: `use_knowledge_base`, `ticket`
  (a `TicketLookupInput`) and/or `inventory` (an `InventoryLookupInput`).
- After routing and after every source, the conditional edge **`next_step`** runs the
  next planned source in a fixed order (tickets → stock → knowledge base) and skips the
  ones the plan doesn't need. Once they're done it picks the answer node:
  - something usable came back (RAG chunks or a tool with `status=ok`) → `generate_answer`;
  - nothing usable and a tool failed or didn't find the ticket → `tool_fallback_answer`;
  - nothing usable and no tool failed → `no_context_answer`.
- `generate_answer` still calls `data.pipelines.rag.generate_answer(question, context)`.
  Tool results go in as extra context blocks titled **`LIVE · Incident manager`** /
  **`LIVE · Inventory manager`**. A new prompt rule says to report LIVE values exactly,
  and that a `COULD NOT CONFIRM` block must be said as such, never guessed.

State grew by three keys (`plan`, `ticket_result`, `inventory_result`), still with no
history. Whether a result key is present is how `next_step` knows a source was already
used.

## Router: how the agent decides

`plan_route(question)` asks the generation model (`gpt-6-luna`, temperature 0) for a
small JSON plan. The prompt describes the three sources, says that a ticket's status or
stock levels never come from the knowledge base, and lists the allowed incident filter
values. Those values are read from `packages/shared/incident_rules.py`, the same rules
the incident API validates with. The output is then:

- validated against the tool contracts. Unknown filter values are dropped (e.g.
  `branch: "narnia"`), and a plan with no sources falls back to the knowledge base;
- replaced by **deterministic rules** if the model fails, times out or returns invalid
  JSON (regex for "ticket/incident 482", stock words, policy words). The plan records
  `router: llm | rules`, so the trace shows which one decided.

The user never names a source. In the 14 recorded runs the model routed every case
correctly (`test_router_was_the_model_and_needed_no_hint_from_the_user`).

## Tools

Both tools:

- **Typed contract.** Input and output are Pydantic models. Output fields mirror the
  service schemas (`IncidentResponse` / `IncidentListItem`, `MedicalSupplyResponse`),
  plus `status: ok | not_found | timeout | error`, the request made, a latency, and a
  message for the trace.
- **Real services, over HTTP.** They call the running API (`AGENT_INTERNAL_API_URL`,
  default `http://127.0.0.1:8000`: inside Docker the agent and the API share the
  container). No fake dataset. The evals were recorded against the API seeded with
  `scripts/seed_incidents.py` (the 94 incidents from `incidents-healthcore.csv`) and
  `seed_inventory.py`.
- **Read-only.** `tools/http.py` only has `get_json()`, with no other HTTP verb in the
  tools package. A test checks that every request is a `GET` and that no
  `.post/.put/.patch/.delete` appears in the tools' source.
- **Explicit timeout: `TOOL_TIMEOUT_SECONDS = 4.0`** (connect + read, overridable by
  env). In the recorded runs the tools answered in 49–105 ms.
- **Never raise.** A timeout, refused connection, HTTP error or unexpected shape comes
  back as `status=timeout|error`. A missing ticket (404) comes back as `status=not_found`.

| Tool | Input | Calls | Auth |
|---|---|---|---|
| `incident_lookup` | `ticket_id`, or filters `status/category/branch/origin` (+ `limit`) | `GET /api/incidents/{id}` or `GET /api/incidents?…` | **None required**: the incident endpoints are public today. The coordinator's token is forwarded anyway. |
| `inventory_lookup` | `product_query` (name/SKU/category words) | `GET /inventory/products`, then matches by name/SKU/category | **JWT required**: the coordinator's own token is forwarded. Without a token the tool doesn't call the service and reports an error. |

**Credentials.** `POST /agent/query` takes the caller's `Authorization: Bearer …` and
passes it to the graph as **runtime context** (`AgentContext`, LangGraph's
`context_schema`). Nodes can read it, but it's never part of the state, so it never
reaches the checkpoints or the traces. The tests check this
(`test_the_callers_token_reaches_the_tools_but_not_the_trace`). The tools read exactly
what that coordinator could read in the backoffice, with no shared service secret.
`AGENT_API_TOKEN` exists only for offline scripts like `record_eval_traces`.

One tool per service: tickets and stock are never combined in one tool.

## Fallback

| Situation | Path | Answer |
|---|---|---|
| Incident service down / timeout, nothing else to say | `lookup_ticket → tool_fallback_answer` | "I couldn't confirm that ticket's status right now: the incident manager didn't respond…" (fixed text, the LLM isn't called, so it can't invent a status) |
| Ticket doesn't exist | `lookup_ticket → tool_fallback_answer` | "I couldn't find ticket #99999 in the incident manager. Please double-check the number." |
| Tool failed but the RAG found the policy | `lookup_ticket → retrieve → generate_answer` | The policy part is answered; the ticket part is given to the model as `COULD NOT CONFIRM` and reported as unconfirmed |
| Router model fails | rules plan | Same graph, `router: rules` in the trace |

## Traces

Each trace (`agent_runs` in `traces.sqlite`) now also has a **`sources_used`** column
(e.g. `incident_manager > knowledge_base`, in execution order). Step outputs include
the router's plan and, for tool nodes, a `tool_call` record: tool, request
(`GET /api/incidents/6`), status, latency, and the ids/statuses or SKUs/stock returned.

```bash
uv run python -m services.agent.tracing list
sqlite3 .agent_state/traces.sqlite \
  "select sources_used, status, count(*) from agent_runs group by 1, 2"
# HTTP (admins): GET /agent/runs?source=incident_manager
```

Example runs (recorded against the real services):

| File | Question | `sources_used` |
|---|---|---|
| `trace-ticket-tool.json` | What's the status of ticket 2? | `incident_manager` |
| `trace-rag.json` | Is there a charge for cancelling 12 hours in advance? | `knowledge_base` |
| `trace-tool-and-rag.json` | Ticket 6 … status, and do we accept Medicaid in Georgia? | `incident_manager > knowledge_base` |
| `trace-tool-fallback.json` | Status of ticket 2 with the incident service down | `incident_manager` → `tool_fallback_answer` |

**What the traces caught:** in `trace-tool-and-rag.json` the `retrieve` step took
60.9 s. One embeddings call to the gateway hung for the full 30 s generation timeout
and succeeded on its automatic retry. Embeddings normally take ~0.3 s, so they now have
their own `EMBED_TIMEOUT_SECONDS=10`.

## Evals (Part 2)

`tests/pipelines/test_agent_routing_evals.py`, on the recorded traces:

| Eval | Criterion |
|---|---|
| `test_ticket_questions_use_the_incident_tool_not_the_rag` (×2) | **Tool, not RAG**: `sources_used == incident_manager`, no `retrieve`, a `GET /api/incidents…` call |
| `test_stock_questions_use_the_inventory_tool_not_the_rag` (×2) | **Tool, not RAG**: inventory only |
| `test_policy_questions_use_the_rag_not_a_tool` (×5) | **RAG, not tool**: `knowledge_base` only, the plan has no ticket/inventory |
| `test_mixed_question_uses_the_tool_then_the_rag` | Both, in order; the answer has the live status and the Georgia/Medicaid policy |
| `test_router_was_the_model_and_needed_no_hint_from_the_user` | The router decided (`llm`); no question names a source |
| `test_incident_service_down_gives_an_honest_fallback` | **Fallback**: tool `error`, `tool_fallback_answer`, no generation, no status word in the answer |
| `test_missing_ticket_is_reported_not_invented` | 404 → "couldn't find ticket #99999" |
| `test_ticket_answer_matches_the_live_status` / `…_live_count` / `test_stock_answer_matches_the_live_quantity` (×2) | The answer repeats the value the service returned |
| `test_tool_calls_were_fast_and_bounded` | Every tool call finished under the 4 s timeout |

Plus 28 offline tests in `test_agent_tools.py` (contracts, 404/timeout/connection
refused/500, read-only, router parsing and rules fallback, every graph path). Part 1's
evals and the RAG tests still pass against the new graph.

```bash
uv run python -m pytest tests/pipelines/      # 132 passed (docs/agent/eval-output.txt)
```

To re-record: start the API with seeded data, log in, then
`AGENT_INTERNAL_API_URL=http://127.0.0.1:8000 AGENT_API_TOKEN=<jwt> uv run python -m services.agent.record_eval_traces`.
