# GraphRAG Intelligence Lab — Design Review

·

## What you're building

You're building a glass-box RAG system: a working GraphRAG engine whose every decision (route, retrieve, fuse, cache, generate) is visible, measurable and comparable. It has three jobs at once:

- **An engine** that answers questions using vector, lexical and graph retrieval, fused and reranked.
- **A teaching lab** that shows graph traversal, vector neighbours, cache decisions and request traces in a UI.
- **A benchmark harness** that compares configurations on quality, latency and cost with reproducible runs.

The README is unusually mature for a planned project: it already bounds graph depth and retries, separates estimated model cost from infra cost, treats similarity as a ranking signal rather than a probability, and puts authorization on the cache path. The flaws below are mostly about **scope, sequencing and a few missing primitives**, not wrong ideas.

## Overall verdict

The concepts are right; the plan is too wide and in the wrong order. The three changes that matter most:

1. **Build the evaluation harness first, not last.** Without a baseline you can't tell whether graph retrieval, reranking or caching helped. The ICLR 2026 GraphRAG-Bench paper found GraphRAG often loses to plain vector RAG on simple fact questions, so "does the graph help here?" must be measured from day one.
2. **Cut the infrastructure in half for v1.** The README needs Neo4j, Qdrant, Redis, PostgreSQL, an OTel collector and Langfuse. Self-hosted Langfuse alone is six services (web, worker, Postgres, ClickHouse, Redis, object storage). That's 10+ containers before you write retrieval code.
3. **Add the missing primitives:** time (facts change), entity resolution as a first-class stage, a data model shared across stores, and a model gateway for cost tracking.

Everything else is refinement.

## Design flaws and fixes

Fourteen issues, highest impact first. The first six would block a "top-end" result; the rest are polish.

| # | Severity | Flaw in the README | Why it hurts | Fix |
| --- | --- | --- | --- | --- |
| 1 | High | Evaluation arrives in Phase 9 | Phases 2–8 are built blind; you can't prove graph, rerank or cache helped | Build a 50–100 question golden set (fact, multi-hop, global, unanswerable, paraphrase) before any retrieval code. Gate every PR on the CI `test-gate`, with DeepEval available opt-in via `[eval]` |
| 2 | High | 10+ services for local dev | Neo4j + Qdrant + Redis + Postgres + OTel collector + self-hosted Langfuse (6 services). Setup eats the learning time | v1: Qdrant, Neo4j, Postgres, Redis only. Use Langfuse Cloud free tier or Arize Phoenix locally. Swap in self-hosted Langfuse once everything else runs |
| 3 | High | No time model; "conflicting facts" and "document updates" have no mechanism | Old facts and new facts sit side by side; the graph can't answer "what was true in March?" | Parked. Keep `ingested_at` for provenance only; drop `valid_from`/`valid_to`, `as_of` filters and conflict handling |
| 4 | High | Three stores hold copies of the same chunks with no consistency plan | A deleted document lingers in Qdrant or Neo4j; cache serves it; citations break | Postgres is the source of truth for `doc_id`, `chunk_id`, `version`, ACL. Writes go through an outbox table; idempotent indexers sync Qdrant and Neo4j; a nightly reconciler diffs them |
| 5 | High | Graph permissions are "applied" but not designed | A traversal can reach allowed nodes through a forbidden edge | Owner/shared-scope ACLs on every chunk, node and edge. Filter inside the Cypher `MATCH`, not after. Add leak tests to the eval set |
| 6 | High | Indexing cost is ignored; only per-request cost is tracked | LLM entity extraction over a corpus is usually the biggest bill in GraphRAG | Track cost per document indexed. Cache extraction calls by content hash. Benchmark a lazy/incremental mode (LazyGraphRAG, LightRAG) against full extraction |
| 7 | Med | Answer cache must isolate callers and index versions | A RAG answer depends on the index version and the user's permissions, not just the query | Key the exact cache on (normalized query, owner/shared scope, index version, prompt version); no semantic or guarded cache tier |
| 8 | Med | Entity resolution is one bullet in Phase 3 | Duplicate entities silently break multi-hop paths; it's the hardest quality problem in graph construction | Make it its own stage: blocking → embedding match → LLM adjudication. Measure merge precision and recall on a labelled sample |
| 9 | Med | Lexical retrieval is a separate box with no engine named | Another service, plus score fusion across systems | Store BM25 as Qdrant sparse vectors and fuse with RRF in one Query API call |
| 10 | Med | Cost math and pricing versions are hand-rolled | Model prices change often; you'd maintain your own price table | Route all model calls through LiteLLM: maintained cost map, per-key and per-tag budgets. Microsoft GraphRAG already depends on it |
| 11 | Med | OTel and Langfuse instrumented separately | Two schemas, duplicate spans | Instrument once with OTel GenAI semantic conventions and export to Langfuse over OTLP. Pin the convention version: it's still in Development status |
| 12 | Med | LLM query router with no measure of its own accuracy | A wrong route costs latency and quality invisibly | Use inline rules only. Label the best strategy per eval question and report route accuracy; no trained classifier |
| 13 | Low | "Parse" is unspecified; citations are "where possible" | Tables and PDFs are where RAG quality dies; weak citations hide hallucinations | Use Docling with structure-aware chunking; keep page and bounding-box provenance. Require claim-level citations and abstain when evidence is thin |
| 14 | Low | Five separate UIs planned | Front-end work swamps the back end | Build one request-facing Ask UI plus graph explorer; drop trace, retrieval, cache and experiment inspectors |

## GitHub projects to study or reuse

Use libraries for plumbing and reimplement the ideas you want to learn. "Reuse" means take it as a dependency; "Study" means read the code, then build your own version and benchmark it against theirs.

| Project | Use | What to take from it | Your module |
| --- | --- | --- | --- |
| [microsoft/graphrag](https://github.com/microsoft/graphrag) | Study + baseline | Community detection and summaries, local vs global search, incremental `update`. Run it as the reference GraphRAG in your benchmark (v3.1.x in 2026) | `graph/`, `evaluation/` |
| [HKUDS/LightRAG](https://github.com/HKUDS/LightRAG) | Study + baseline | Dual-level (entity / theme) retrieval, incremental graph updates without rebuilds; \~39k stars, EMNLP 2025 paper | `retrieval/`, `ingestion/` |
| [getzep/graphiti](https://github.com/getzep/graphiti) | Study | Episode provenance and hybrid semantic + keyword + graph search | `graph/`, `ingestion/` |
| [neo4j/neo4j-graphrag-python](https://github.com/neo4j/neo4j-graphrag-python) | Reuse | `VectorCypherRetriever`, `HybridCypherRetriever`, `SimpleKGPipeline`. Saves weeks of Cypher glue | `graph/`, `retrieval/` |
| [docling-project/docling](https://github.com/docling-project/docling) | Reuse | Layout, reading order, tables, OCR into one lossless document model; MIT, runs locally | `ingestion/` |
| [qdrant/fastembed](https://github.com/qdrant/fastembed) | Reuse | BM25 / SPLADE sparse vectors and ColBERT multivectors for Qdrant hybrid search and reranking | `retrieval/` |
| [BerriAI/litellm](https://github.com/BerriAI/litellm) | Reuse | One API for all providers, maintained model cost map, provider / model / tag budgets | `llm/`, `observability/` |
| [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph) | Reuse | Stable since 1.0 (Oct 2025): state graphs for the request pipeline | `orchestration/` |
| [langfuse/langfuse](https://github.com/langfuse/langfuse) | Reuse | OTel-native traces, token cost, evals, prompt versions; MIT core | `observability/` |
| [GraphRAG-Bench/GraphRAG-Benchmark](https://github.com/GraphRAG-Bench/GraphRAG-Benchmark) | Reuse | Tiered tasks (fact → reasoning → summarization) for testing when graphs help | `evaluation/` |
| [confident-ai/deepeval](https://github.com/confident-ai/deepeval) | Reuse | Optional LLM-as-judge for evaluation runs | `evaluation/` |

Avoid Kuzu: it was archived in October 2025 and is read-only.

## Concepts to add

Turn each concept into an experiment with a measured result; that's what makes this a top-end project rather than a tutorial clone.

| Concept | Why it's current | Experiment to run in your lab |
| --- | --- | --- |
| When graphs help vs hurt | GraphRAG-Bench (ICLR 2026) shows vanilla RAG matches or beats GraphRAG on simple fact retrieval | Vector-only vs graph vs hybrid, scored per question category. Publish the crossover chart |
| Lazy and incremental indexing | LazyGraphRAG claims indexing cost on par with vector RAG, about 0.1% of full GraphRAG | Full extraction vs lazy vs incremental: indexing dollars per 1k pages against answer quality |
| Sparse + dense hybrid with RRF | Qdrant's Query API fuses BM25 sparse and dense prefetches server-side | Dense vs BM25 vs RRF vs distribution-based fusion on queries with IDs, codes and acronyms |
| Late-interaction reranking | ColBERT multivectors sit between bi-encoders and cross-encoders on speed and accuracy | Cross-encoder vs ColBERT rerank: nDCG@10 gain per added millisecond |
| Provider prompt caching | Reuses the model's prompt prefix; OTel GenAI added cache-token attributes in v1.40 | Put the system prompt and stable context first; track cache-read tokens and cost saved per request |
| Bounded inline orchestration | Every node must stay inside a latency and cost budget | Route with inline rules, check evidence, apply one bounded retry; report cost per *correct* answer, not per request |
| GenAI-standard telemetry | OTel GenAI conventions cover inference, embeddings, retrieval and agents | Emit `gen_ai.*` spans for every stage; build p50/p95 per stage from `gen_ai.client.operation.duration` |
| Indirect prompt-injection defense | Retrieved text is untrusted input | Seed test fixtures with poisoned docs; measure attack success rate before and after delimiting and instruction filtering |

## Current system architecture

The stores stay the same (`PostgreSQL`, `Qdrant`, `Neo4j`, `Redis`); PostgreSQL owns document/thread/outbox truth while downstream indexes synchronize asynchronously. Exact-cache hits short-circuit at the cache step; cache misses run retrieval, optional reranking, the grounded evidence gate, and bounded generation.

- **Removed:** the standalone lexical service (BM25 now lives in Qdrant), separate OTel + Langfuse instrumentation (one OTel pipeline exports to Langfuse), legacy external fallback routes, and unbacked placeholder metrics/views.
- **Grounded answering & abstention:** All chat and evaluation queries default to `answer_policy="grounded_only"`, answering strictly from ACL-filtered document evidence with chunk-ID citations (`[chk_...]`). When retrieved evidence fails the relevance gate (`EVIDENCE_MIN_DENSE_COSINE=0.55` / `EVIDENCE_MIN_RERANK_SCORE=0.0`) or lacks grounded support (`[NOT_FOUND]`), the pipeline abstains (`abstain`) cleanly rather than falling back outside the indexed corpus.
- **Per-answer evidence & route badges (`/ask`):** Answers render inline `[chk_...]` citation pills (highlighting citations whose source documents were deleted or modified), a route badge (`graph`, `hybrid`, `vector`, `abstain`, or `cached`), and a lazy-loaded 2D `EvidenceInspector` showing the traversed Neo4j path, relation-labelled edges, and step list. Golden-candidate export (`useAddToGolden`) is disabled in the UI behind `GOLDEN_EXPORT_ENABLED = false` pending end-to-end promotion work.
- **Grouped 2D community graph explorer (`/graph`):** Lazy-loaded with `react-force-graph-2d`. For each caller, the backend builds the caller's ACL-filtered visible entity subgraph from Neo4j (enforcing `RetrievalFilter` / Cypher ACL predicates and the `SAME_AS` endpoint guard), isolates zero-degree nodes into a collapsed `"Unconnected"` group (hidden behind a toggle showing its count), and runs deterministic `networkx.louvain_communities` (fixed seed `42`, weighted by `CO_OCCURS` counts). Results are cached in Redis per `(index_version, acl_scope.scope_key(), is_admin, algorithm_version)` and labeled from top weighted-degree entities (no LLM). Clicking a bubble expands up to 150 member entities (`truncated` flag when capped); `/api/v1/graph/search` resolves entity hits to their `group_id`; `/api/v1/graph/neighbors/{entity_id}` fetches up to 25 1-hop neighbors; the side inspector shows mentioning chunks, related answers, and `"Ask about this"` navigation to `/ask`.
- **Outbox consistency & dead-letter handling:** Every write goes through PostgreSQL's transactional outbox (`outbox_worker.py`), updating Qdrant chunk/entity collections, Neo4j document/entity graphs, and per-owner Redis `index_version` counters. Unknown or retired event types (including legacy `WEB_WRITE_BACK` rows) are marked `DEAD_LETTER` rather than crashing or retrying indefinitely, and `app.tools.purge_web_docs` inspects legacy web rows (`--dry-run` by default). The multi-store `reconciler` defaults to `--dry-run` with strict `read_only=True` refusal across PostgreSQL, Qdrant, and Neo4j; `REPAIR=1` re-queues drifted documents, while entity drift is report-only.
- **Opt-in DeepEval judge:** `deepeval>=4.3` is an optional extra (`uv sync --extra eval`), disabled in pytest (`-p no:deepeval`) and CI (`EVAL_JUDGE_ENABLED=false`), and enabled locally via `make eval JUDGE=1`.
- **Tracing:** OpenTelemetry spans exported directly to Langfuse Cloud over OTLP; no local collector or self-hosted Langfuse.

## Final product structure

This is the complete product in one tree: every module from the design review has a home, so you can build it end to end in one stretch. Modules depend only downward (`api` → `orchestration` → `retrieval`/`graph`/`cache` → `domain`), so you can work on any folder without waiting on another.

```text
graphrag-intelligence-lab/
├── backend/
│   ├── pyproject.toml                 # uv-managed; Python 3.11+
│   ├── app/
│   │   ├── main.py                    # FastAPI app factory and lifespan
│   │   ├── api/                       # routes + Pydantic schemas
│   │   ├── cache/                     # exact response cache and outbox invalidation
│   │   ├── core/                      # settings, auth, owner/shared ACL, extraction helpers
│   │   ├── db/                        # SQL models, outbox, repositories
│   │   ├── domain/                    # Document, Chunk, Entity, Relation, Evidence, Answer
│   │   ├── evaluation/                # datasets, metrics, optional DeepEval judge, runner
│   │   ├── graph/                     # bounded graph retrievers and 2D Louvain community explorer
│   │   ├── history/                   # query history
│   │   ├── indexing/                  # outbox worker (dead-letter safe), Qdrant/Neo4j indexers, read-only/repair reconciler
│   │   ├── ingestion/                 # parse, chunk, GLiNER extraction, entity resolution
│   │   ├── llm/                       # LiteLLM gateway and grounded citation checks
│   │   ├── observability/             # OpenTelemetry tracer
│   │   ├── orchestration/             # state, inline boundaries, grounded_only workflow
│   │   ├── retrieval/                 # dense, sparse, hybrid, rerank, shared filters
│   │   ├── security/                  # prompt-injection filtering and redaction
│   │   └── tools/                     # eval CLI, compare, perf_baseline, purge_web_docs
│   ├── alembic/                       # schema migrations
│   └── tests/                         # unit, integration and eval tests
├── frontend/
│   └── src/
│       ├── lib/api/                   # typed client generated from OpenAPI
│       ├── pages/                     # Ask, Graph, Documents, Threads, Settings, Overview
│       └── features/                  # graph canvas, prompt composer, result panels
├── evals/                             # user-supplied golden datasets (no demo corpus)
├── infra/
│   └── docker-compose.yml             # postgres, qdrant, neo4j, neo4j-test, redis
├── .github/workflows/ci.yml            # lint, format check, typecheck, unit tests
├── docs/                              # ADRs and experiment write-ups
├── Makefile                           # up, migrate, eval, test
├── .env.example
└── README.md
```

### Stack per layer

| Layer | Tools |
| --- | --- |
| API | FastAPI, Pydantic, Uvicorn |
| Orchestration | LangGraph state graph with inline boundaries |
| Stores | PostgreSQL, Qdrant, Neo4j, Redis (exact response cache) |
| Ingestion | Markdown parsing, GLiNER, FastEmbed, neo4j-graphrag `SimpleKGPipeline` as a reference |
| Models | LiteLLM in front of every LLM, embedding and rerank call |
| Observability | OpenTelemetry GenAI conventions → Langfuse |
| Evaluation | Opt-in DeepEval judge (`uv sync --extra eval`, off in CI), GraphRAG-Bench-style datasets |
| Frontend | React, TypeScript, Vite, `react-force-graph-2d` (lazy-loaded 2D community & evidence graphs) |

### Definition of done

The product is complete when all of these hold:

- [ ] `make up && make migrate` boots the live app; `make eval` runs offline eval from a clean clone
- [ ] Every request has one trace with per-stage latency, tokens and cost
- [ ] Golden-set scores are reported per category by `make eval` (no generated-asset gate)
- [ ] Hybrid retrieval beats dense-only on nDCG@10 (measured baseline: it does **not**; see
      `STATUS.md` §0.1–§0.2)
- [ ] Graph retrieval wins on multi-hop questions without losing on fact lookups
- [ ] Deleting a document removes it from Qdrant, Neo4j and the cache (reconciler clean)
- [ ] Zero results from ACL leak tests; prompt-injection success rate measured and reported
- [ ] Exact-cache hit latency is under 50 ms with owner/shared-scope isolation verified

## Local setup

### Prerequisites

- Docker Desktop (or Docker Engine + Compose v2)
- [`uv`](https://docs.astral.sh/uv/) for the Python backend
- Node.js 20+ for the frontend

Copy `.env.example` to `.env` and set the secrets you need (`GEMINI_API_KEY` may also live in
`backend/.env`). Both files are git-ignored; only `.env.example` is tracked.

### One PostgreSQL, and it must be the Docker one

The whole stack (app, ingestion CLI, reconciler, Alembic) resolves `DATABASE_URL` from the same
settings, and Docker Compose publishes PostgreSQL on **host port 5433 by default**. That port was
chosen so the project's Docker Postgres can coexist with a native PostgreSQL installation that
already owns the default 5432: both servers can run at the same time without either one shadowing
the other. The host port is controlled by `POSTGRES_PORT`, which must agree in `.env`,
`infra/docker-compose.yml`, and the backend defaults.

A second PostgreSQL on the *same* port is still dangerous: one server can win IPv4 and another
IPv6, and part of the stack silently writes to the wrong database. To prevent that, `make up` runs
a preflight check and **fails** if the configured port is already served by anything that is not
the project's Docker Postgres.

If something else is listening on the configured port, stop it (or pick another free
`POSTGRES_PORT`). You do **not** need to stop a native PostgreSQL on 5432 — that is the point of
using 5433.

**Windows (elevated PowerShell), only if the service owns the configured port:**

```powershell
Get-Service *postgres*
Stop-Service <name>
```

**macOS:**

```bash
brew services stop postgresql@17
```

**Linux (systemd):**

```bash
sudo systemctl stop postgresql
```

### Bring-up & Makefile targets

```bash
make up             # preflight + docker compose up -d --wait (Postgres, Qdrant, Neo4j, Redis)
make migrate        # Alembic upgrade head; creates/updates the schema
make reconcile      # runs migrate + reconciler in --dry-run (pass REPAIR=1 to re-queue document drift)
make dev            # runs migrate + boots FastAPI API with backend/dev-writes.env
make frontend-dev   # Vite dev server on :3000 (use `make frontend-build` for production bundle)
make worker         # outbox worker syncing Qdrant/Neo4j/Redis (loads backend/dev-writes.env)
make worker-ingest  # background document ingestion worker (loads backend/dev-writes.env)
# Upload your own documents via the UI/API.
# OFFLINE EVAL ONLY: `make ingest` loads corpus data into live stores (loads backend/dev-writes.env).

# Testing, evaluation & code quality
make test-unit      # isolated unit suite via tests.gate_runner
make test-int       # live-container integration suite via tests.gate_runner
make test-gate      # CI gate: test-unit + test-int + eval-zero-leak
make test           # full pytest suite
make eval           # isolated eval run on golden split (pass JUDGE=1 for opt-in DeepEval judge)
make eval-zero-leak # ACL zero-leak gate on isolated eval stores
make eval-compare   # five-config retrieval comparison table (dense/sparse/hybrid/full/graph_forced)
make calibrate-judge # calibrate opt-in LLM judge against evals/calibration/
make perf-baseline  # latency/cache baseline on isolated eval stores
make lint           # ruff check app tests
make format         # ruff format app tests
make typecheck      # mypy app tests
make check          # lint + typecheck + test + ruff format --check
```

Alembic is the only way the production schema changes. The app, the ingestion CLI, and the
reconciler all verify that `alembic_version` exists at startup and refuse to run if it does not,
so a fresh clone must run `make migrate` (which the targets above do for you). Applying
`Base.metadata.create_all` is reserved for the test suite.

Each of those processes logs the resolved `DATABASE_URL` (password redacted) and the identity of
the server that answers it (`inet_server_port`, `data_directory`), so it is obvious whether a run
is talking to the Docker Postgres or to a stray native install. By default the URL is
`postgresql+asyncpg://…@localhost:5433/graphrag_lab`.

## Sources

- [When to use Graphs in RAG (GraphRAG-Bench), ICLR 2026](https://liner.com/review/when-to-use-graphs-in-rag-a-comprehensive-analysis-for)
- [GraphRAG-Bench repository](https://github.com/Powerkrieger/GraphRAG-Benchmark)
- [Microsoft GraphRAG 1.0 and LazyGraphRAG announcement](https://www.microsoft.com/en-us/research/blog/moving-to-graphrag-1-0-streamlining-ergonomics-for-developers-and-users/)
- [LazyGraphRAG cost figures](https://www.thestack.technology/microsoft-lazygraphrag/)
- [Microsoft GraphRAG v3.1.2 release](https://sourceforge.net/projects/graphrag.mirror/files/v3.1.2/)
- [LightRAG overview](https://www.beri.net/learning/lightrag-graph-rag-docs)
- [HippoRAG 2 paper](https://arxiv.org/html/2502.14802)
- [Graphiti README](https://github.com/peabodyAdmin/graphiti) and [Zep temporal KG paper summary](https://signals.aktagon.com/articles/2026/07/zep-a-temporal-knowledge-graph-architecture-for-agent-memory/)
- [neo4j-graphrag retrievers](https://docsearch.algolia.com/mcp/docs/repo/neo4j/neo4j-graphrag-python)
- [Docling](https://github.com/api-evangelist/docling)
- [Qdrant hybrid search](https://qdrant.tech/documentation/search-tuning/hybrid-search/) and [multivector reranking](https://qdrant.tech/documentation/tutorials-search-engineering/using-multivector-representations/)
- [RedisVL SemanticCache API](https://redis.io/docs/latest/develop/ai/redisvl/0.27.1/api/cache/)
- [vCache: Verified Semantic Prompt Caching](https://arxiv.org/html/2502.03771v5)
- [LiteLLM spend tracking](https://docs.litellm.ai/docs/proxy/cost_tracking.md) and [budget routing](https://docs.litellm.ai/docs/proxy/provider_budget_routing.md)
- [OpenTelemetry GenAI conventions status](https://www.truefoundry.com/blog/opentelemetry-genai-semantic-conventions) and [version timeline](https://www.greptime.com/blogs/2026-05-09-opentelemetry-genai-semantic-conventions)
- [Langfuse v3 self-host stack](https://railway.com/deploy/langfuse-llm-observability)
- [LangGraph 1.0 GA](https://changelog.langchain.com/announcements/ann_lxOZRCoFw2Qn9)
- [RAG evaluation tools compared](https://futureagi.com/blog/best-rag-evaluation-tools-2026/)
- [Kuzu archived; FalkorDB migration](https://www.falkordb.com/blog/kuzudb-to-falkordb-migration/)
