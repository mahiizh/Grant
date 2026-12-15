"""Deterministic performance baseline for isolated Grant eval stores.

This tool measures Ask, ingestion, and cache-invalidation timings without
touching developer/production stores. It is a baseline harness, not a Cognee
parity claim.

Store overrides are applied before importing app modules so Settings cannot
capture developer defaults.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from app.core.config import Settings

_BOOTSTRAP = Settings()
os.environ["POSTGRES_DB"] = _BOOTSTRAP.EVAL_POSTGRES_DB
os.environ["QDRANT_COLLECTION"] = _BOOTSTRAP.EVAL_QDRANT_COLLECTION
os.environ["QDRANT_ENTITY_COLLECTION"] = _BOOTSTRAP.EVAL_QDRANT_ENTITY_COLLECTION
os.environ["REDIS_DB"] = str(_BOOTSTRAP.EVAL_REDIS_DB)
# Isolated baseline must never target the developer Neo4j instance.
os.environ["NEO4J_URI"] = os.environ.get("NEO4J_TEST_URI", "bolt://localhost:7688")

# Imported after env overrides on purpose. ruff: noqa: E402
import asyncpg  # type: ignore[import-untyped]  # noqa: E402
from qdrant_client import AsyncQdrantClient, models  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.cache.invalidation import CacheInvalidator  # noqa: E402
from app.core.acl import ACLScope  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.store_guard import assert_writable_stores  # noqa: E402
from app.db.postgres import announce_database_identity, get_engine, get_session, verify_schema  # noqa: E402
from app.evaluation.perf_baseline import (  # noqa: E402
    PerfSample,
    build_perf_report,
    build_viewer_scope,
    render_markdown_report,
)
from app.evaluation.runner import EvaluationRunner  # noqa: E402
from app.indexing.outbox_worker import OutboxWorker  # noqa: E402
from app.ingestion.corpus import iter_corpus_files  # noqa: E402
from app.ingestion.pipeline import IngestionPipeline  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parents[2]
DEFAULT_QUERIES = [
    "What is this system about?",
    "Summarize the main entities and relationships.",
    "What happened in the most recent incident?",
]


def _validate_identifier(name: str) -> str:
    if not name or not all(ch.isalnum() or ch == "_" for ch in name):
        raise ValueError(f"Unsafe PostgreSQL identifier: {name!r}")
    return name


def _check_isolation() -> None:
    settings = get_settings()
    if settings.POSTGRES_DB == _BOOTSTRAP.POSTGRES_DB:
        raise RuntimeError(
            "Perf baseline DB resolves to developer database "
            f"({settings.POSTGRES_DB!r}); refusing to run."
        )
    if settings.QDRANT_COLLECTION == _BOOTSTRAP.QDRANT_COLLECTION:
        raise RuntimeError(
            "Perf baseline Qdrant collection resolves to developer collection "
            f"({settings.QDRANT_COLLECTION!r}); refusing to run."
        )


async def _recreate_eval_database() -> None:
    settings = get_settings()
    db_name = _validate_identifier(settings.POSTGRES_DB)
    conn = await asyncpg.connect(
        host=settings.POSTGRES_HOST,
        port=settings.POSTGRES_PORT,
        user=settings.POSTGRES_USER,
        password=settings.POSTGRES_PASSWORD,
        database="postgres",
        timeout=10,
    )
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()


def _run_alembic_upgrade() -> None:
    env = dict(os.environ)
    env["POSTGRES_DB"] = get_settings().POSTGRES_DB
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_DIR),
        env=env,
        check=True,
    )


async def _reset_qdrant() -> None:
    settings = get_settings()
    assert_writable_stores(settings)
    client = AsyncQdrantClient(
        url=f"http://{settings.QDRANT_HOST}:{settings.QDRANT_PORT}",
        check_compatibility=False,
    )
    try:
        for name in (settings.QDRANT_COLLECTION, settings.QDRANT_ENTITY_COLLECTION):
            if await client.collection_exists(name):
                await client.delete_collection(name)
        await client.create_collection(
            collection_name=settings.QDRANT_COLLECTION,
            vectors_config={
                "dense": models.VectorParams(
                    size=settings.EMBEDDING_DIM, distance=models.Distance.COSINE
                )
            },
            sparse_vectors_config={"sparse": models.SparseVectorParams()},
        )
        await client.create_collection(
            collection_name=settings.QDRANT_ENTITY_COLLECTION,
            vectors_config=models.VectorParams(
                size=settings.EMBEDDING_DIM, distance=models.Distance.COSINE
            ),
        )
    finally:
        await client.close()


def _load_acl_manifest(corpus_dir: Path, manifest_path: str | Path | None) -> dict[str, ACLScope]:
    path = (
        Path(manifest_path).expanduser().resolve()
        if manifest_path
        else corpus_dir / "acl_manifest.json"
    )
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"ACL manifest must be a JSON object: {path}")
    known_files = {p.name for p in iter_corpus_files(corpus_dir)}
    scopes: dict[str, ACLScope] = {}
    for filename, entry in payload.items():
        if filename not in known_files or not isinstance(entry, dict):
            continue
        scopes[filename] = ACLScope(
            owner_user_id=entry.get("owner_user_id"),
            shared_scope=entry.get("shared_scope"),
        )
    return scopes


async def _ingest_corpus(corpus_dir: Path, acl_scopes: dict[str, ACLScope]) -> PerfSample:
    files = list(iter_corpus_files(corpus_dir))
    started = time.perf_counter()
    ingested = 0
    errors: list[str] = []
    for path in files:
        scope = acl_scopes.get(path.name, ACLScope.public())
        try:
            async with get_session() as session:
                await IngestionPipeline.ingest_file(
                    session=session,
                    file_path=path,
                    acl_scope=scope,
                    owner_user_id=scope.owner_user_id,
                )
            ingested += 1
        except Exception as exc:  # pragma: no cover - exercised in integration runs
            errors.append(f"{path.name}: {exc}")
    outbox_started = time.perf_counter()
    processed = await OutboxWorker().drain()
    outbox_ms = (time.perf_counter() - outbox_started) * 1000.0
    total_ms = (time.perf_counter() - started) * 1000.0

    async with get_engine().connect() as conn:
        docs = int((await conn.execute(text("select count(*) from documents"))).scalar_one())
        chunks = int((await conn.execute(text("select count(*) from chunks"))).scalar_one())
    return PerfSample(
        kind="ingestion",
        name="corpus_ingest",
        ok=not errors,
        latency_ms=round(total_ms, 2),
        metadata={
            "files_seen": len(files),
            "documents_ingested": ingested,
            "documents_in_db": docs,
            "chunks_in_db": chunks,
            "outbox_events_processed": processed,
            "outbox_drain_ms": round(outbox_ms, 2),
            "errors": errors[:20],
        },
    )


def _load_queries(path: str | None) -> list[str]:
    if not path:
        return list(DEFAULT_QUERIES)
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Queries file not found: {p}")
    if p.suffix.lower() == ".json":
        payload = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(payload, list):
            return [str(q).strip() for q in payload if str(q).strip()]
        raise ValueError("JSON queries file must contain a list of strings")
    # text file: one query per line
    return [
        line.strip()
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


async def _run_ask_samples(
    orchestrator: Any,
    queries: list[str],
    *,
    iterations: int,
    warmup: int,
    retrieval_only: bool,
    answer_policy: str,
    viewer_scope: ACLScope,
    owner_user_id: str | None,
    is_admin: bool,
) -> list[PerfSample]:
    samples: list[PerfSample] = []
    all_runs = (["__warmup__"] * warmup) + queries * iterations
    for idx, query in enumerate(all_runs):
        is_warmup = query == "__warmup__"
        q = queries[0] if is_warmup else query
        started = time.perf_counter()
        try:
            state = await orchestrator.run(
                query=q,
                retrieval_only=retrieval_only,
                answer_policy=answer_policy,  # type: ignore[arg-type]
                acl_scope=viewer_scope,
                owner_user_id=owner_user_id,
                is_admin=is_admin,
            )
            latency = (time.perf_counter() - started) * 1000.0
            if is_warmup:
                continue
            samples.append(
                PerfSample(
                    kind="ask",
                    name=q[:80],
                    ok=True,
                    latency_ms=round(latency, 2),
                    metadata={
                        "route": state.get("route"),
                        "cache_status": "hit" if state.get("is_cached") else "miss",
                        "cache_hit_kind": state.get("cache_hit_kind"),
                        "retrieval_degraded": bool(state.get("retrieval_degraded", False)),
                        "source_kind": state.get("source_kind"),
                        "is_abstention": bool(state.get("is_abstention")),
                        "citations_valid": bool(state.get("citations_valid")),
                        "retrieval_latency_ms": float(
                            state.get("retrieval_latency_ms", 0.0) or 0.0
                        ),
                        "evidence_count": len(state.get("evidence") or []),
                        "stage_timings_ms": dict(state.get("stage_timings_ms") or {}),
                        "iteration": (idx - warmup) // max(1, len(queries)) + 1,
                    },
                )
            )
        except Exception as exc:  # pragma: no cover
            latency = (time.perf_counter() - started) * 1000.0
            if is_warmup:
                continue
            samples.append(
                PerfSample(
                    kind="ask",
                    name=q[:80],
                    ok=False,
                    latency_ms=round(latency, 2),
                    metadata={"error": str(exc)[:500]},
                )
            )
    return samples


async def _cache_invalidation_sample(
    orchestrator: Any,
    *,
    viewer_scope: ACLScope,
    owner_user_id: str | None,
    is_admin: bool,
) -> PerfSample:
    """Measure exact-cache invalidation path on isolated Redis."""
    started = time.perf_counter()
    try:
        # Seed one cached answer.
        state = await orchestrator.run(
            query="Cache invalidation baseline probe",
            retrieval_only=False,
            answer_policy="grounded_only",
            acl_scope=viewer_scope,
            owner_user_id=owner_user_id,
            is_admin=is_admin,
        )
        invalidator = CacheInvalidator(exact_cache=orchestrator.exact_cache)
        inv_started = time.perf_counter()
        summary = invalidator.handle_outbox_event(
            "CACHE_INVALIDATED",
            {"owner_user_id": None, "doc_id": "__perf_baseline_doc__", "shared_scope": None},
        )
        inv_ms = (time.perf_counter() - inv_started) * 1000.0
        return PerfSample(
            kind="cache_invalidation",
            name="cache_invalidated_event",
            ok=True,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            metadata={
                "invalidation_ms": round(inv_ms, 2),
                "cache_status": "hit" if state.get("is_cached") else "miss",
                "summary": summary,
            },
        )
    except Exception as exc:  # pragma: no cover
        return PerfSample(
            kind="cache_invalidation",
            name="cache_invalidated_event",
            ok=False,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            metadata={"error": str(exc)[:500]},
        )


class StubModelGateway:
    """Deterministic fixed-latency stub LLM for harness measurements only.

    STUB LLM: no end-to-end LLM latency/cost/token claims.
    """

    def __init__(self, latency_ms: float = 25.0, model: str = "stub/fixed-latency") -> None:
        self.latency_ms = float(latency_ms)
        self.model = model
        self.default_model = model
        self.max_budget = 999.0
        self.max_run_budget = 999.0
        self.cache_enabled = False
        self.cache_dir = Path(".llm_cache_stub")
        self._total_spent_usd = 0.0
        self._total_calls = 0
        self._cache_hits = 0

    def reset_usage(self) -> None:
        self._total_spent_usd = 0.0
        self._total_calls = 0
        self._cache_hits = 0

    def _extract_citations(self, prompt: str) -> list[str]:
        ids = re.findall(r'<source_chunk\s+id="([^"]+)"', prompt)
        if ids:
            # deterministic, unique, preserve order
            seen = set()
            out = []
            for i in ids:
                if i not in seen:
                    seen.add(i)
                    out.append(i)
            return out[:3]
        urls = re.findall(r"\[(https?://[^\]\s]+)\]", prompt)
        seen = set()
        out = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                out.append(u)
        return out[:2]

    def _make_content(self, prompt: str) -> str:
        citations = self._extract_citations(prompt)
        if citations:
            cite_str = " ".join(f"[{c}]" for c in citations)
            return f"Stub deterministic answer based on provided evidence. {cite_str}"
        return "I do not have sufficient information in the provided documentation to answer this question."

    async def complete(
        self,
        prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
        max_tokens: int = 800,
        temperature: float = 0.1,
        mock_response: str | None = None,
    ) -> Any:
        from app.llm.gateway import ModelResponse, ModelUsage

        await asyncio.sleep(self.latency_ms / 1000.0)
        content = mock_response if mock_response is not None else self._make_content(prompt)
        usage = ModelUsage(
            prompt_tokens=max(1, len(prompt.split())),
            completion_tokens=max(1, len(content.split())),
            total_tokens=max(2, len(prompt.split()) + len(content.split())),
            cost_usd=0.0,
        )
        self._total_calls += 1
        return ModelResponse(content=content, model=model or self.model, usage=usage, cached=False)

    async def stream_complete(
        self,
        prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
        max_tokens: int = 800,
        temperature: float = 0.1,
        mock_response: str | None = None,
        on_token: Any = None,
    ) -> Any:
        resp = await self.complete(
            prompt=prompt,
            system_prompt=system_prompt,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            mock_response=mock_response,
        )
        if on_token is not None:
            for tok in resp.content.split():
                on_token(tok + " ")
        return resp


def _git_sha() -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(BACKEND_DIR.parent), text=True
        )
        return out.strip()[:12]
    except Exception:
        return None


async def _run(args: argparse.Namespace) -> int:
    _check_isolation()
    settings = get_settings()
    samples: list[PerfSample] = []

    corpus_dir = Path(args.corpus_dir).expanduser().resolve() if args.corpus_dir else None
    if corpus_dir and not corpus_dir.is_dir():
        raise FileNotFoundError(f"Corpus directory not found: {corpus_dir}")

    print(f"Perf baseline DB:         {settings.POSTGRES_DB}")
    print(f"Perf baseline Qdrant:     {settings.QDRANT_COLLECTION}")
    print(f"Perf baseline Redis DB:   {settings.REDIS_DB}")
    print(f"Perf baseline Neo4j:      {settings.NEO4J_URI}")

    if not args.skip_prepare:
        await _recreate_eval_database()
        _run_alembic_upgrade()
        await _reset_qdrant()
        await announce_database_identity()
        await verify_schema()
        if corpus_dir:
            acl_scopes = _load_acl_manifest(corpus_dir, args.acl_manifest)
            ingest_sample = await _ingest_corpus(corpus_dir, acl_scopes)
            samples.append(ingest_sample)
            print(f"Ingestion: {ingest_sample.metadata}")
    else:
        await announce_database_identity()
        await verify_schema()

    queries = _load_queries(args.queries_file)
    viewer_scope = build_viewer_scope(args.viewer_owner, args.viewer_shared_scope)
    is_admin = not args.no_admin
    orchestrator = EvaluationRunner.build_production_orchestrator(cache_enabled=not args.no_cache)
    llm_mode = getattr(args, "llm_mode", "real")
    stub_latency_ms = float(getattr(args, "stub_latency_ms", 25.0))
    if llm_mode == "stub":
        orchestrator.gateway = StubModelGateway(latency_ms=stub_latency_ms)
        print(f"STUB LLM: no end-to-end LLM latency/cost/token claims (fixed {stub_latency_ms}ms)")
    try:
        if args.clear_exact_cache and orchestrator.cache_enabled:
            orchestrator.exact_cache.clear()
        print(
            f"Perf baseline viewer:     scope={viewer_scope.scope_key()} "
            f"owner={args.viewer_owner!r} admin={is_admin}"
        )
        if not args.skip_ask:
            ask_samples = await _run_ask_samples(
                orchestrator,
                queries,
                iterations=args.iterations,
                warmup=args.warmup,
                retrieval_only=args.retrieval_only,
                answer_policy=args.answer_policy,
                viewer_scope=viewer_scope,
                owner_user_id=args.viewer_owner,
                is_admin=is_admin,
            )
            samples.extend(ask_samples)
        if args.include_cache_invalidation:
            samples.append(
                await _cache_invalidation_sample(
                    orchestrator,
                    viewer_scope=viewer_scope,
                    owner_user_id=args.viewer_owner,
                    is_admin=is_admin,
                )
            )
    finally:
        await orchestrator.graph_retriever.close()

    report = build_perf_report(
        samples,
        context={
            "git_sha": _git_sha(),
            "retrieval_only": args.retrieval_only,
            "answer_policy": args.answer_policy,
            "iterations": args.iterations,
            "warmup": args.warmup,
            "queries": len(queries),
            "corpus_dir": str(corpus_dir) if corpus_dir else None,
            "postgres_db": settings.POSTGRES_DB,
            "qdrant_collection": settings.QDRANT_COLLECTION,
            "redis_db": settings.REDIS_DB,
            "neo4j_uri": settings.NEO4J_URI,
            "viewer_scope": viewer_scope.scope_key(),
            "viewer_owner": args.viewer_owner,
            "viewer_shared_scope": args.viewer_shared_scope,
            "is_admin": is_admin,
            "exact_cache_cleared": bool(args.clear_exact_cache and orchestrator.cache_enabled),
            "llm_mode": getattr(args, "llm_mode", "real"),
            "stub_latency_ms": float(getattr(args, "stub_latency_ms", 25.0))
            if getattr(args, "llm_mode", "real") == "stub"
            else None,
            "stub_label": "STUB LLM: no end-to-end LLM latency/cost/token claims"
            if getattr(args, "llm_mode", "real") == "stub"
            else None,
        },
    )
    if getattr(args, "llm_mode", "real") == "stub":
        report = {
            "stub_label": "STUB LLM: no end-to-end LLM latency/cost/token claims",
            "llm_mode": "stub",
            "stub_latency_ms": float(getattr(args, "stub_latency_ms", 25.0)),
            **report,
        }

    if args.json_report:
        json_path = Path(args.json_report).expanduser().resolve()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Wrote JSON report: {json_path}")
    if args.md_report:
        md_path = Path(args.md_report).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown_report(report), encoding="utf-8")
        print(f"Wrote Markdown report: {md_path}")

    # Console summary
    summary = report["summary"]["latency_ms"]
    print(
        "Baseline summary: "
        f"samples={report['summary']['total_samples']} "
        f"ok={report['summary']['ok_samples']} "
        f"errors={report['summary']['error_samples']} "
        f"p50={summary['p50']}ms p95={summary['p95']}ms p99={summary['p99']}ms"
    )
    return 0 if report["summary"]["error_samples"] == 0 else 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run isolated Grant performance baseline.")
    parser.add_argument("--corpus-dir", default=_BOOTSTRAP.EVAL_CORPUS_DIR)
    parser.add_argument("--acl-manifest", default=None)
    parser.add_argument(
        "--queries-file", default=None, help="JSON list or text file with one query per line."
    )
    parser.add_argument("--iterations", type=int, default=1)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument(
        "--retrieval-only", action="store_true", help="Skip generation; measure retrieval path."
    )
    parser.add_argument("--answer-policy", choices=["grounded_only"], default="grounded_only")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument(
        "--clear-exact-cache",
        action="store_true",
        help="Clear isolated Redis exact cache before measuring (recommended).",
    )
    parser.add_argument("--viewer-owner", default=None, help="Owner user id used for Ask samples.")
    parser.add_argument(
        "--viewer-shared-scope",
        default=None,
        help="Shared scope used for Ask samples.",
    )
    parser.add_argument(
        "--no-admin",
        action="store_true",
        help="Run Ask samples without admin bypass (default: admin).",
    )
    parser.add_argument(
        "--skip-prepare",
        action="store_true",
        help="Reuse existing isolated stores; do not recreate/ingest.",
    )
    parser.add_argument("--skip-ask", action="store_true")
    parser.add_argument("--include-cache-invalidation", action="store_true")
    parser.add_argument("--json-report", default=None)
    parser.add_argument("--md-report", default=None)
    parser.add_argument(
        "--llm-mode",
        choices=["real", "stub"],
        default="real",
        help="real=provider LLM, stub=deterministic fixed-latency harness gateway",
    )
    parser.add_argument(
        "--stub-latency-ms",
        type=float,
        default=25.0,
        help="Fixed stub LLM latency in ms (harness only)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
