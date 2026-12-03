# Performance & Efficiency Roadmap

This document tracks the post-hardening optimization plan. Batch 0-3 ACL/correctness hardening is complete; performance work is handled as separate approved batches.

## Current status

- **Batch 4A (Benchmark/SLO Baseline): complete** — harness, JSON/Markdown reports, isolated stores, and `make test-gate` green.
- **Batch 4B (Ask-path): rerank score cache implemented and verified** — bounded process-local cache keyed by model/query/text/max length; candidate lists remain ACL-filtered before scoring.
- **Exact answer cache scope fix: complete** — cache only answers whose derived scope equals the selected query scope; reranked evidence and cache payloads preserve `acl_scope`.
- Goal: measure before optimizing. No Cognee parity claim without head-to-head benchmark evidence.

### Measured smoke baselines (isolated eval stores)

**Retrieval-only smoke** (`evals/corpus`, 5 queries, 3 iterations, 1 warmup) initially showed rerank domination (p50 358ms). Cold-model confound; back-to-back A/B on same prepared stores isolated rerank cache:

| Metric | Cache off | Cache on |
|---|---:|---:|
| Ask p50 | 77.33 ms | 53.75 ms |
| Ask p95 | 118.00 ms | 96.33 ms |
| rerank p50 | 34.71 ms | 0.46 ms |
| rerank mean | 33.41 ms | 10.63 ms |

**Generation-mode smoke** (`evals/corpus`, 3 targeted answerable queries, 2 iterations, 1 warmup, `grounded_only`, `--skip-prepare`):

| Metric | Value |
|---|---:|
| Ask p50 / p95 | 265.64 ms / 1491.85 ms |
| Cache hit rate (exact answer cache) | 0.0 |
| Abstention rate | 0.0 |
| Citation valid rate | 1.0 |

Stage means (ms): embed 120.18, qdrant 45.00, rerank 113.13, llm 314.08. Iteration 2 LLM dropped sharply (0.7–15ms) while exact answer cache still reported miss — gateway LLM disk cache was hitting.

**Exact-cache miss root cause and fix:** production reranking rebuilt `Evidence` without `acl_scope`, so safe-scope cacheability failed closed and no answer was written. Redis exact-cache serialization also dropped evidence `acl_scope`. Failing tests were added first, then both paths now preserve ACL metadata. Post-fix generation smoke (`--skip-prepare --no-admin --clear-exact-cache`, 3 targeted queries, 2 iterations, 1 warmup):

| Metric | Value |
|---|---:|
| Ask p50 / p95 | 78.12 ms / 90.32 ms |
| Cache hit rate (exact answer cache) | 0.5 |
| Abstention rate | 0.3333 |
| Citation valid rate | 1.0 |
| Exact cache entries after run | 2 |

The shared-scope probe correctly abstains for a public non-admin viewer and is not cached; the public sentinel and PaymentGateway answers hit on repeat. Full gate after the fix: 259 unit, 19 integration, ACL zero-leak PASS.

**Caveat:** smoke corpus is tiny (4 chunks); not representative. Use a larger fixed corpus/query set before making optimization decisions.

### Representative isolated baseline (18 docs / 66 chunks)

Generated fixtures under `.tmp/perf-corpus` (12 public, 3 `ops-oncall` shared, 3 owner-private docs) and fixed query sets under `evals/perf_large_*.txt` were ingested into the isolated eval stores. This is still synthetic benchmark data, not production data.

| Run | Result |
|---|---|
| Retrieval-only (12 queries, 3 iterations, 1 warmup, public non-admin) | Ask p50/p95/p99 239.49 / 1135.41 / 1323.24 ms; embed mean 123.83 ms, Qdrant mean 50.21 ms, rerank mean 229.80 ms; ingestion 18 docs / 66 chunks / 102 outbox events |
| Generation, public viewer (8 queries, 2 iterations, 1 warmup) | Ask p50/p95 353.55 / 2388.07 ms; exact cache hit rate 0.25; abstention rate 0.5; citation valid rate 1.0; rerank mean 573.32 ms, LLM mean 543.43 ms |
| Generation, owner positive control (`usr_alice_01`) | AliceLedger answer hit on repeat; private sentinel correctly abstains for this LLM prompt |
| Generation, shared positive control (`ops-oncall`) | Shared sentinel and OpsEscalation answers hit on repeat |

The public generation abstention rate is driven by LLM answerability on half the sentinel prompts, not by a cache failure; cached successful answers replay in 10–28 ms versus ~2 s cold. The measured dominant costs are cold rerank and LLM generation; proceed to the next 4B optimization only after selecting one against these reports.

## Guardrails

- Preserve ACL boundaries, `SAME_AS` endpoint checks, citation guard, and positive controls.
- Use isolated eval/test stores only for benchmarks; no production connections/writes by assistant.
- Failing test first for behavior changes; run `make test-gate` after approved items.
- Keep cache keys scope-safe: owner, ACL scope hash, index version, prompt/config version, answer policy.

## Planned batches

| Batch | Focus | Primary outcome |
|---|---|---|
| 4A | Benchmark/SLO baseline | Deterministic Ask/ingestion/cache-invalidation baseline, JSON+Markdown report |
| 4B | Ask-path optimization | **In progress.** Done: rerank score cache; query embedding cache (0ms hit stage, controlled A/B: embed p50 5.96→0.00ms, mean 9.84→2.56ms on repeated retrieval set); adaptive rerank cap (`RERANK_ADAPTIVE_ENABLED`, cap 6, top_k floor); parallel dense+sparse retrieval (`asyncio.gather`); shared default Qdrant client in `HybridRetriever`. Gates green (269 unit / 19 integration / ACL zero-leak). Open: comparable generation A/B for adaptive rerank (synthetic gen set unstable: abstention 1.0/no LLM in recent runs), then LLM context compaction or Qdrant/retrieval tuning by measured bottleneck. |
| 4C | Cache invalidation | Indexed Redis invalidation, TTLs, versioned namespaces |
| 4D | Ingestion throughput/recovery | Bulk writes, durable extraction cache, per-stage checkpoints/resume |
| 4E | Graph scaling | Neo4j indexes, bounded traversal, seed cache, SAME_AS-safe optimization |
| 4F | Storage/ops tuning | Canonical text storage, retention/archive, DB pool/index tuning |
| 4G | Frontend scale | Server-side graph paging/clustering, incremental rendering |
| 4H | Optional single-store mode | Postgres-only memory mode behind flag |

## Batch 4A deliverables

- Benchmark harness CLI on isolated eval stores
- JSON + Markdown reports
- p50/p95/p99 and stage-level bottleneck summary
- ACL/citation correctness preserved
- `make test-gate` green

## Next measured step

1. ~~**Investigate exact answer cache miss on repeated identical queries**~~ **Complete:** reranker and cache serialization now preserve `acl_scope`; repeat hits confirmed post-fix.
2. ~~**Run representative baseline** on larger fixed corpus/query set~~ **Complete:** retrieval-only and generation reports are in `.tmp/perf-large-*.json/.md`, including owner/shared positive controls.
3. **4B next:** obtain a comparable grounded generation A/B for adaptive rerank (stable non-abstaining query set, isolated stores, exact cache cleared; report rerank/LLM p50/p95, abstention, citation valid, ACL positive controls). Then pick next 4B item by measured bottleneck: LLM context compaction (high grounding risk) or further Qdrant/retrieval tuning.

## Decision rule

After Batch 4A, pick the next batch by measured bottleneck: LLM, rerank, Qdrant, Neo4j, ingestion, invalidation, cache hit rate, or frontend. Do not optimize by intuition.
