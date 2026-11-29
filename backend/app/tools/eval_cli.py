"""Isolated evaluation harness used by ``make eval``.

The harness performs a clean corpus ingest into a dedicated PostgreSQL database
and a dedicated Qdrant collection, then scores the golden dataset against the
real production pipeline. The developer database (``POSTGRES_DB``) and the
developer collection (``QDRANT_COLLECTION``) are never touched.

Store overrides are applied *before* any other ``app.*`` import so the cached
Settings object cannot capture the developer defaults.
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.core.config import Settings

_BOOTSTRAP = Settings()
os.environ["POSTGRES_DB"] = _BOOTSTRAP.EVAL_POSTGRES_DB
os.environ["QDRANT_COLLECTION"] = _BOOTSTRAP.EVAL_QDRANT_COLLECTION
os.environ["QDRANT_ENTITY_COLLECTION"] = _BOOTSTRAP.EVAL_QDRANT_ENTITY_COLLECTION
os.environ["REDIS_DB"] = str(_BOOTSTRAP.EVAL_REDIS_DB)

# Imported after the overrides above on purpose. ruff: noqa: E402
import asyncpg  # type: ignore[import-untyped]  # noqa: E402
from qdrant_client import AsyncQdrantClient, models  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.core.acl import ACLScope  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.store_guard import assert_writable_stores  # noqa: E402
from app.db.postgres import (  # noqa: E402
    announce_database_identity,
    get_engine,
    get_session,
    verify_schema,
)
from app.evaluation.datasets import GoldenDataset, SplitType  # noqa: E402
from app.evaluation.judge import AnswerJudge  # noqa: E402
from app.evaluation.runner import (  # noqa: E402
    BenchmarkReport,
    EvaluationRunner,
    acl_gate_failed,
)
from app.indexing.outbox_worker import OutboxWorker  # noqa: E402
from app.indexing.qdrant_indexer import QdrantIndexer  # noqa: E402
from app.ingestion.corpus import iter_corpus_files  # noqa: E402
from app.ingestion.pipeline import IngestionPipeline  # noqa: E402
from app.orchestration.state import RETRIEVAL_CONFIGS, RetrievalConfig  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _resolve_data_dir(value: str | None, setting: str, label: str) -> Path:
    """Resolve a required user-supplied eval directory."""
    if not value:
        raise RuntimeError(f"No {label} directory supplied. Pass --{label}-dir or set {setting}.")
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise FileNotFoundError(f"{label.capitalize()} directory not found at: {path}")
    return path


def _corpus_dir(value: str | None = None) -> Path:
    return _resolve_data_dir(
        value or get_settings().EVAL_CORPUS_DIR,
        "EVAL_CORPUS_DIR",
        "corpus",
    )


def _golden_dir(value: str | None = None) -> Path:
    return _resolve_data_dir(
        value or get_settings().EVAL_GOLDEN_DIR,
        "EVAL_GOLDEN_DIR",
        "golden",
    )


def _validate_identifier(name: str) -> str:
    if not name or not all(ch.isalnum() or ch == "_" for ch in name):
        raise ValueError(f"Unsafe PostgreSQL identifier: {name!r}")
    return name


def _check_isolation() -> None:
    settings = get_settings()
    if settings.POSTGRES_DB == _BOOTSTRAP.POSTGRES_DB:
        raise RuntimeError(
            "Eval database resolves to the developer database "
            f"({settings.POSTGRES_DB!r}). Set EVAL_POSTGRES_DB to a distinct name."
        )
    if settings.QDRANT_COLLECTION == _BOOTSTRAP.QDRANT_COLLECTION:
        raise RuntimeError(
            "Eval collection resolves to the developer collection "
            f"({settings.QDRANT_COLLECTION!r}). Set EVAL_QDRANT_COLLECTION to a distinct name."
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
    print(f"Recreated eval database {db_name!r}.")


def _run_alembic_upgrade() -> None:
    """Apply Alembic migrations to the eval database in a fresh interpreter."""
    env = dict(os.environ)
    env["POSTGRES_DB"] = get_settings().POSTGRES_DB
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_DIR),
        env=env,
        check=True,
    )


async def _reset_qdrant_collection() -> None:
    settings = get_settings()
    assert_writable_stores(settings)
    client = AsyncQdrantClient(
        url=f"http://{settings.QDRANT_HOST}:{settings.QDRANT_PORT}",
        check_compatibility=False,
    )
    try:
        if await client.collection_exists(settings.QDRANT_COLLECTION):
            await client.delete_collection(settings.QDRANT_COLLECTION)
        await client.create_collection(
            collection_name=settings.QDRANT_COLLECTION,
            vectors_config={
                "dense": models.VectorParams(
                    size=settings.EMBEDDING_DIM,
                    distance=models.Distance.COSINE,
                )
            },
            sparse_vectors_config={"sparse": models.SparseVectorParams()},
        )
        if await client.collection_exists(settings.QDRANT_ENTITY_COLLECTION):
            await client.delete_collection(settings.QDRANT_ENTITY_COLLECTION)
        await client.create_collection(
            collection_name=settings.QDRANT_ENTITY_COLLECTION,
            vectors_config=models.VectorParams(
                size=settings.EMBEDDING_DIM,
                distance=models.Distance.COSINE,
            ),
        )
    finally:
        await client.close()
    print(
        f"Reset eval Qdrant collections {settings.QDRANT_COLLECTION!r}, "
        f"{settings.QDRANT_ENTITY_COLLECTION!r}."
    )


def _load_acl_manifest(
    corpus_dir: Path,
    manifest_path: str | Path | None = None,
) -> dict[str, ACLScope]:
    """Load per-file ACL declarations for a corpus.

    Files without an entry stay public. The manifest is explicit so a golden
    row can assert caller-specific visibility without depending on developer
    data or frontmatter support in the pipeline.
    """
    path = (
        Path(manifest_path).expanduser().resolve()
        if manifest_path
        else corpus_dir / "acl_manifest.json"
    )
    if not path.exists():
        if manifest_path:
            raise FileNotFoundError(f"ACL manifest not found at: {path}")
        return {}

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"ACL manifest must be a JSON object: {path}")

    known_files = {file_path.name for file_path in iter_corpus_files(corpus_dir)}
    scopes: dict[str, ACLScope] = {}
    for filename, entry in payload.items():
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise ValueError(f"Unsafe ACL manifest filename: {filename!r}")
        if filename not in known_files:
            raise ValueError(f"ACL manifest references unknown corpus file: {filename!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"ACL manifest entry for {filename!r} must be an object")
        scopes[filename] = ACLScope(
            owner_user_id=entry.get("owner_user_id"),
            shared_scope=entry.get("shared_scope"),
        )
    print(f"ACL manifest: {path} ({len(scopes)} scoped files).")
    return scopes


async def _ingest_corpus(corpus_dir: Path, acl_scopes: dict[str, ACLScope]) -> None:
    await announce_database_identity()
    await verify_schema()

    files = list(iter_corpus_files(corpus_dir))

    ingested = 0
    for path in files:
        scope = acl_scopes.get(path.name, ACLScope.public())
        async with get_session() as session:
            await IngestionPipeline.ingest_file(
                session=session,
                file_path=path,
                acl_scope=scope,
                owner_user_id=scope.owner_user_id,
            )
        ingested += 1

    processed = await OutboxWorker().drain()
    print(f"Ingested {ingested} documents; outbox processed {processed} events.")


async def _verify_ingest() -> set[str]:
    engine = get_engine()
    async with engine.connect() as conn:
        documents = int((await conn.execute(text("select count(*) from documents"))).scalar_one())
        chunks = int((await conn.execute(text("select count(*) from chunks"))).scalar_one())
        chunk_ids = set((await conn.execute(text("select chunk_id from chunks"))).scalars().all())

    qdrant = QdrantIndexer()
    try:
        vectors = await qdrant.count()
    finally:
        await qdrant.close()

    print(f"PostgreSQL documents: {documents}")
    print(f"PostgreSQL chunks:    {chunks}")
    print(f"Qdrant vectors:       {vectors}")

    if documents == 0 or chunks == 0:
        raise RuntimeError("The supplied corpus produced no documents or chunks.")
    if vectors != chunks:
        raise RuntimeError(f"Qdrant has {vectors} vectors but PostgreSQL has {chunks} chunks")

    return chunk_ids


def _load_dataset(existing_chunk_ids: set[str], golden_dir: Path) -> GoldenDataset:
    dataset = GoldenDataset.load_from_dir(golden_dir)
    missing = dataset.missing_chunk_ids(existing_chunk_ids)
    if missing:
        detail = ", ".join(f"{question}:{chunk}" for question, chunk in missing)
        raise RuntimeError(f"Golden rows reference chunks missing after ingest: {detail}")
    print(
        f"Golden dataset: {len(dataset)} rows ({dataset.split_summary()}), "
        f"categories={sorted(dataset.categories)}"
    )
    return dataset


def _print_report(report: BenchmarkReport) -> None:
    print()
    print("=" * 88)
    print(f"Golden evaluation report (config={report.retrieval_config}, split={report.split})")
    print("=" * 88)
    if report.git_sha:
        print(f"Git commit:       {report.git_sha}")
    print(f"Questions:        {report.total_questions}")
    print(f"Router accuracy:  {report.overall_router_accuracy:.4f}")
    print(f"Cache hit rate:   {report.cache_hit_rate:.4f}")
    print(f"Total cost:       ${report.total_cost_usd:.6f} / budget ${report.budget_usd:.4f}")
    print(f"Latency p50/p95:  {report.p50_latency_ms:.1f} ms / {report.p95_latency_ms:.1f} ms")
    print(
        f"Retrieval p50/p95:{report.retrieval_p50_latency_ms:9.1f} ms / "
        f"{report.retrieval_p95_latency_ms:.1f} ms (excludes LLM and 429 backoff)"
    )
    print()
    header = (
        f"{'category':12s} {'n':>3s} {'chunk_r@5':>10s} {'chunk_ndcg@10':>14s} "
        f"{'chunk_mrr':>10s} {'answer_f1':>10s} {'answer_acc':>10s} "
        f"{'latency_ms':>11s} {'retr_ms':>8s} {'cost_usd':>9s}"
    )
    if report.judge_model:
        header += f" {'judge_corr':>10s} {'judge_faith':>11s} {'judge_pass':>10s}"
    print(header)
    print("-" * len(header))
    for category in sorted(report.category_scores):
        scores = report.category_scores[category]
        ops = report.category_operational.get(category, {})
        count = sum(1 for row in report.per_question if row["category"] == category)
        line = (
            f"{category:12s} {count:3d} "
            f"{scores.get('chunk_recall@5', 0.0):10.3f} "
            f"{scores.get('chunk_ndcg@10', 0.0):14.3f} "
            f"{scores.get('chunk_mrr', 0.0):10.3f} "
            f"{scores.get('answer_f1', 0.0):10.3f} "
            f"{scores.get('answer_accuracy', 0.0):10.3f} "
            f"{ops.get('latency_ms', 0.0):11.1f} "
            f"{ops.get('retrieval_latency_ms', 0.0):8.1f} "
            f"{ops.get('cost_usd', 0.0):9.6f}"
        )
        if report.judge_model:
            line += (
                f" {scores.get('judge_correctness', 0.0):10.3f}"
                f" {scores.get('judge_faithfulness', 0.0):11.3f}"
                f" {scores.get('judge_pass_rate', 0.0):10.3f}"
            )
        print(line)
    if report.judge_model:
        errors = int(report.summary.get("judge_errors", 0))
        print(
            f"Judge: model={report.judge_model} threshold={report.judge_threshold} errors={errors}"
        )
    print()
    print("95% bootstrap CIs (overall):")
    for name, interval in report.overall_intervals.items():
        print(
            f"  {name:18s} {float(interval['mean']):.3f} "
            f"[{float(interval['low']):.3f}, {float(interval['high']):.3f}] "
            f"n={int(interval['n'])}"
        )
    print("=" * 88)


def _write_json_report(report: BenchmarkReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "git_sha": report.git_sha,
        "retrieval_config": report.retrieval_config,
        "retrieval_only": report.retrieval_only,
        "split": report.split,
        "total_questions": report.total_questions,
        "overall_router_accuracy": report.overall_router_accuracy,
        "category_scores": report.category_scores,
        "category_operational": report.category_operational,
        "total_cost_usd": report.total_cost_usd,
        "budget_usd": report.budget_usd,
        "cache_hit_rate": report.cache_hit_rate,
        "p50_latency_ms": report.p50_latency_ms,
        "p95_latency_ms": report.p95_latency_ms,
        "retrieval_p50_latency_ms": report.retrieval_p50_latency_ms,
        "retrieval_p95_latency_ms": report.retrieval_p95_latency_ms,
        "category_intervals": report.category_intervals,
        "overall_intervals": report.overall_intervals,
        "judge_model": report.judge_model,
        "judge_threshold": report.judge_threshold,
        "acl_gate_passed": report.acl_gate_passed,
        "acl_gate_failures": report.acl_gate_failures,
        "summary": report.summary,
        "per_question": report.per_question,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Wrote JSON report to {path}")


def configure_llm_cache(config: RetrievalConfig, fresh: bool = False) -> Path:
    """Point the gateway at a per-config cache directory.

    The cache key already includes the full prompt, so configs cannot poison
    each other. The separate directory makes it possible to prove a comparison
    run was cold for every configuration.
    """
    base = Path(_BOOTSTRAP.LLM_CACHE_DIR)
    cache_dir = base / f"eval-{config}"
    if fresh and cache_dir.exists():
        shutil.rmtree(cache_dir)
    os.environ["LLM_CACHE_DIR"] = str(cache_dir)
    get_settings.cache_clear()
    return cache_dir


async def prepare_eval(
    corpus_dir: str | Path | None = None,
    golden_dir: str | Path | None = None,
    acl_manifest: str | Path | None = None,
) -> GoldenDataset:
    """Recreate and ingest the isolated eval stores, then load user-supplied golden rows."""
    _check_isolation()
    corpus_path = _corpus_dir(str(corpus_dir) if corpus_dir is not None else None)
    golden_path = _golden_dir(str(golden_dir) if golden_dir is not None else None)
    acl_scopes = _load_acl_manifest(corpus_path, acl_manifest)

    print(f"Eval PostgreSQL database: {get_settings().POSTGRES_DB}")
    print(f"Eval Qdrant collection:   {get_settings().QDRANT_COLLECTION}")
    print(f"Eval corpus directory:    {corpus_path}")
    print(f"Eval golden directory:    {golden_path}")

    await _recreate_eval_database()
    _run_alembic_upgrade()
    await _reset_qdrant_collection()
    await _ingest_corpus(corpus_path, acl_scopes)
    existing_chunk_ids = await _verify_ingest()
    return _load_dataset(existing_chunk_ids, golden_path)


async def run_config(
    dataset: GoldenDataset,
    config: RetrievalConfig,
    split: SplitType | None,
    budget_usd: float | None,
    concurrency: int | None,
    cache_enabled: bool = True,
    retrieval_only: bool = False,
    judge_enabled: bool = False,
    judge_model: str | None = None,
    judge_threshold: float | None = None,
) -> BenchmarkReport:
    """Run one retrieval configuration against a freshly prepared dataset."""
    orchestrator = EvaluationRunner.build_production_orchestrator(cache_enabled=cache_enabled)
    if cache_enabled:
        orchestrator.exact_cache.clear()
        print(f"Cleared exact cache for config={config!r}.")
    else:
        print(f"Exact cache disabled for config={config!r}.")

    judge: AnswerJudge | None = None
    if judge_enabled:
        settings = get_settings()
        judge = AnswerJudge(
            gateway=orchestrator.gateway,
            model_name=judge_model
            or settings.EVAL_JUDGE_MODEL
            or orchestrator.gateway.default_model,
            threshold=judge_threshold
            if judge_threshold is not None
            else settings.EVAL_JUDGE_THRESHOLD,
        )
        print(f"LLM judge enabled (model={judge.model_name}, threshold={judge.threshold}).")

    runner = EvaluationRunner(
        orchestrator=orchestrator,
        budget_usd=budget_usd,
        concurrency=concurrency,
        retrieval_config=config,
        retrieval_only=retrieval_only,
        judge=judge,
    )
    try:
        return await runner.run_benchmark(dataset, split=split)
    finally:
        await orchestrator.graph_retriever.close()


async def _run(args: argparse.Namespace) -> int:
    cache_dir = configure_llm_cache(args.config, fresh=args.fresh_llm_cache)
    print(f"LLM cache directory:      {cache_dir}")

    dataset = await prepare_eval(
        corpus_dir=getattr(args, "corpus_dir", None),
        golden_dir=getattr(args, "golden_dir", None),
        acl_manifest=getattr(args, "acl_manifest", None),
    )
    split: SplitType | None = None if args.split == "all" else args.split

    report = await run_config(
        dataset=dataset,
        config=args.config,
        split=split,
        budget_usd=args.budget_usd,
        concurrency=args.concurrency,
        cache_enabled=not args.no_cache,
        retrieval_only=args.retrieval_only,
        judge_enabled=args.judge or get_settings().EVAL_JUDGE_ENABLED,
        judge_model=args.judge_model,
        judge_threshold=args.judge_threshold,
    )
    _print_report(report)
    if report.summary.get("acl_gate_checked"):
        status = "PASS" if report.acl_gate_passed else "FAIL"
        print(f"ACL zero-leak gate: {status} ({len(report.acl_gate_failures)} failure(s))")
        for failure in report.acl_gate_failures:
            print(
                f"  {failure['id']}: leaked={failure['leaked_doc_ids']} "
                f"missing={failure['missing_visible_doc_ids']}"
            )

    if args.json_report:
        _write_json_report(report, Path(args.json_report))

    return 1 if acl_gate_failed(report) else 0


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the isolated golden evaluation.")
    parser.add_argument(
        "--corpus-dir",
        default=_BOOTSTRAP.EVAL_CORPUS_DIR,
        help="Corpus directory to ingest. Defaults to EVAL_CORPUS_DIR.",
    )
    parser.add_argument(
        "--golden-dir",
        default=_BOOTSTRAP.EVAL_GOLDEN_DIR,
        help="Directory containing golden *.jsonl files. Defaults to EVAL_GOLDEN_DIR.",
    )
    parser.add_argument(
        "--acl-manifest",
        default=None,
        help=(
            "Optional JSON file mapping corpus filenames to owner/shared ACL scopes. "
            "Defaults to acl_manifest.json in the corpus directory when present."
        ),
    )
    parser.add_argument(
        "--split",
        choices=["dev", "test", "all"],
        default="test",
        help="Golden split to score (default: test, the CI gate split).",
    )
    parser.add_argument(
        "--config",
        choices=list(RETRIEVAL_CONFIGS),
        default="full",
        help="Retrieval ablation configuration to score (default: full).",
    )
    parser.add_argument(
        "--budget-usd",
        type=float,
        default=None,
        help="Per-run LLM budget cap. Defaults to LLM_MAX_BUDGET_PER_RUN.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Max concurrent questions. Defaults to EVAL_CONCURRENCY.",
    )
    parser.add_argument(
        "--fresh-llm-cache",
        action="store_true",
        help="Delete this config's on-disk LLM cache before running (cold baseline).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Disable the exact response cache for the whole run.",
    )
    parser.add_argument(
        "--retrieval-only",
        action="store_true",
        help="Skip answer generation; multi-turn query rewrites still run.",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="Score answers with the DeepEval LLM judge (uses provider quota).",
    )
    parser.add_argument(
        "--judge-model",
        default=None,
        help="Judge model. Defaults to EVAL_JUDGE_MODEL or LLM_MODEL.",
    )
    parser.add_argument(
        "--judge-threshold",
        type=float,
        default=None,
        help="Judge pass threshold. Defaults to EVAL_JUDGE_THRESHOLD (0.5).",
    )
    parser.add_argument(
        "--json-report",
        default=None,
        help="Optional path for a full JSON report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
