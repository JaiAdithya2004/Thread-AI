# Thread — AI Memory for Teams

Thread turns scattered team knowledge (email, code, calendars) into **searchable, source-linked facts**. Ask *"Why did we choose Postgres over DynamoDB?"* or *"When is the interview now?"* and get an answer with citations, instead of digging through old threads.

Unlike a basic RAG chatbot, Thread extracts structured facts, tracks how they change, keeps the history, and abstains when the evidence is not there.

> **Core idea:** reconcile changing facts and retrieve answers with provenance, instead of treating every message as an isolated chunk.

## What you get

- **Connected sources:** Gmail, GitHub and Google Calendar through Composio-managed OAuth. Each person connects their own tools; sync runs per person and per app.
- **Facts, not chunks:** an LLM extracts short factual statements with source, team scope and access controls.
- **History that stays:** when a fact changes, the old one is marked replaced, not deleted, so you can ask both "what is it now?" and "what was it before?".
- **Hybrid retrieval:** vector search and PostgreSQL full-text search, merged with Reciprocal Rank Fusion, then filtered by who is allowed to see what.
- **Grounded answers:** citations to fact records, and "I don't have that information" when evidence is weak.
- **Teams and goals:** team-scoped knowledge, team KPIs with progress, edit and history, member profiles, and invite links that can be sent from inside the app.
- **Interfaces:** web app and REST API, plus MCP, CLI and Slack-facing code in the repo.

## How it works

```mermaid
flowchart LR
    A[Gmail · GitHub · Calendar] --> B[Per-member sync]
    B --> C[Normalize and deduplicate]
    C --> D[LLM fact extraction]
    D --> E[Reconcile with existing facts]
    E --> F[(PostgreSQL + pgvector)]
    F --> G[Hybrid retrieval]
    G --> H[Access and team filters]
    H --> I[Answer with citations]
    E --> K[Version and conflict history]
```

1. **Sync:** every 15 minutes a GitHub Actions job fetches, for each member and each connected app, only what is newer than that app's checkpoint. A checkpoint moves forward only after a successful pass, and failures retry with backoff.
2. **Ingest:** each item becomes an episode; content hashes make repeats a no-op, and an edited item is stored as a new version.
3. **Extract:** an LLM pulls facts out of each new episode using criteria specific to its source.
4. **Reconcile:** each new fact is compared with its nearest existing facts and judged duplicate, replacement, contradiction or unrelated. Replaced facts stay available for history questions.
5. **Retrieve and answer:** semantic and keyword search run together, results are filtered by access, and the answer is written from the retrieved facts. Every search is recorded in an append-only ledger.

Data pulled by connectors is private to the member who connected it by default; manually recorded facts are shared with the team.

## Evaluation at a glance

Measured, not asserted. Method, full tables and caveats are in [docs/EVALUATION.md](docs/EVALUATION.md).

**Controlled benchmark** (fictional 44-fact company, 3 runs; not production data)

| Measure | Result |
|---|---|
| Retrieval hit@5 (hybrid) | 1.000 (a ceiling at this corpus size); full-text alone 0.244 |
| Answer correctness | 135 / 135 |
| Citations real and supportive | 143 / 143 |
| Unanswerable questions refused | 30 / 30 |
| Faithfulness (LLM judge) | 0.956 |
| Supersession F1 | **0.85**, vs 0.12 for exact-subject matching and 0.48 for similarity alone |
| Changing-fact chains answered with the current value | 41 / 42, vs 0 / 42 with reconciliation off |

**End to end from raw messages** (36 messages, single run)

| Measure | Result |
|---|---|
| Claims captured / groundedness | 38/39 / 62/62 |
| Update chains fully correct | 11/12, with 0 facts wrongly retired |
| Questions answered correctly | 26/28 |
| Prompt-injection attempts resisted | 3/3 |

**Late-arrival benchmark** (14 chains, 30 versions, older data synced after newer; single run)

| Arrival order | Source dates ignored | Source dates used |
|---|---|---|
| In order | 14/14 chains correct | 14/14 |
| Newest first | **0/14**, newest fact retired in every chain | **14/14** |
| Shuffled | **1/14**, newest fact retired in 13 chains | **14/14** |

**Live workspace audit** (one real workspace, Gmail + GitHub + Calendar, 2026-12-09)

| Measure | Result |
|---|---|
| Synced data | 208 items → 121 facts (117 current, 4 replaced) |
| Right fact retrieved | 12 / 12 sampled questions |
| Written answer correct and cited | 7 / 9 (2 wrongly abstained) |
| Questions with no answer in the data | 4 / 4 correctly answered "I don't know" |
| Replacements that picked the right older fact | 4 / 4 |
| Sync health | all member and app checkpoints fresh, 0 failures |
| Wasted extraction calls | 106 of 208 items produced no facts |

**Test suite:** **495 automated tests pass** (10 skipped when optional services are unavailable), covering ingestion, extraction, reconciliation, retrieval, authentication, isolation, privacy, KPIs, invites and the API. Browser and load suites exist but were not run for this figure. Tenant-isolation and row-level-security checks are hard CI gates.

**Not measured yet:** more than one real user, concurrent load, extraction F1 on large real corpora, and any independently written question set. The live audit questions were written by the workspace owner.

## Known limitations

- **Recency follows the source date.** When two facts are updates of each other, the one from the later email, event or commit is current, even if it was synced first. Measured on a late-arrival benchmark with synthetic dates; missing or wrong real timestamps fall back to the old behaviour and are untested.
- **Future-dated changes** ("the price *will* rise in January") can retire today's fact too early.
- **Sync is polling.** Fresh data can be up to ~15 minutes old, GitHub sync is capped at 50 repos and ignores comments, and the calendar is mostly noise (54 of 67 events produced no facts).
- **Connector data is private per member,** so a founder sees teammates' items only if sharing is turned on. This is a product decision still open.
- **Scale is untested.** The sync is one scheduled job; a queue with workers is the next step before large teams.

## Architecture and technology

| Layer | Implementation |
|---|---|
| API and app | Python, FastAPI, single-page web UI |
| Database | PostgreSQL 16 on Supabase, pgvector, full-text search, row-level security |
| Retrieval | Vector similarity, full-text, RRF, access filtering |
| LLM | LiteLLM with Gemini models and an OpenRouter fallback; embeddings `gemini-embedding-001` (768-dim) |
| Connectors | Composio-managed OAuth |
| Authentication | Clerk, with sessions verified on the server |
| Hosting | Vercel serverless plus Supabase |
| Scheduled sync | GitHub Actions, one-shot sync every 15 minutes with a concurrency lock |
| Observability | Structured JSON logs with trace ids, the search ledger, per-call cost records, health endpoints, retries and circuit breakers. Prometheus, Sentry and Langfuse are implemented but not active in the hosted deployment |

An optional long-running worker and webhook path exists in the code but needs Redis and a persistent host, so it is not the hosted ingestion path.

## Security and data isolation

- **Row-level security** in PostgreSQL protects tenant data alongside application-level checks.
- **Fact-level access:** facts carry team and visibility metadata, and retrieval filters by the caller's permissions.
- **Server-derived identity:** authorization uses the verified session, never an id supplied in a request body. Emails are taken from Clerk, and only verified ones are used.
- **Secrets:** platform keys come from environment variables; customer LLM keys are encrypted at rest and never returned by the API.
- **Audit:** every search records the query and the fact references returned.
- **Safe failure:** if synthesis is unavailable the system returns ranked evidence instead of inventing an answer.

## Documentation

| Document | What it covers |
|---|---|
| [docs/EVALUATION.md](docs/EVALUATION.md) | Evaluation method, full benchmark tables, live audit, limits |
| [docs/PRODUCT_OVERVIEW.md](docs/PRODUCT_OVERVIEW.md) | The problem, the RAG design, where LangChain and Langfuse fit |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Components, data model, request flows, deployment |
| [docs/SYSTEM_BOUNDARIES.md](docs/SYSTEM_BOUNDARIES.md) | Implemented vs planned: tool boundaries, permissions, isolation, recovery |
| [docs/performance.md](docs/performance.md) | Latency and cost notes |

## Run it

```bash
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres pgvector/pgvector:pg16
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
pip install -r requirements.txt && pip install -e .
uvicorn brain.wrappers.api:app --port 7070

python -m evals.bench && python -m evals.aggregate   # controlled benchmark
python -m evals.e2e synthetic                        # end-to-end benchmark
pytest -q                                            # tests and regression gate
```

The benchmark recreates its own `ws_bench_*` workspaces, so it refuses to run against a non-local `DATABASE_URL`.
