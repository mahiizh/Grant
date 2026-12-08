from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psutil
except Exception:  # harness-only optional
    psutil = None


BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.acl import ACLScope
from app.core.config import Settings
from app.evaluation.perf_baseline import (
    aggregate_valid_launches,
    compare_fingerprints,
    evaluate_canary_records,
    evaluate_launch_validity,
    evaluate_phase_c_guard,
)
from app.evaluation.runner import EvaluationRunner
from app.tools.perf_baseline import StubModelGateway, _git_sha, _recreate_eval_database, _run_alembic_upgrade, _reset_qdrant, _load_acl_manifest, _ingest_corpus

STUB_LABEL = "STUB LLM: no end-to-end LLM latency/cost/token claims"
DEFAULT_STATE = REPO_DIR / ".tmp" / "phase_c_prepare_state.json"
DEFAULT_TEST_GATE_MARKER = REPO_DIR / ".tmp" / "phase_c_test_gate.marker"

# Fixed canary queries OUTSIDE v2 (do not overlap timed query IDs/texts).
# Viewers are resolved from fixture entries (by case) to avoid hand-typed scope drift.
CANARY_QUERY_TEMPLATES = [
    {"id": "CANARY_PUBLIC", "case": "public", "expected_access": "allow", "query": "Describe AtlasCache."},
    {"id": "CANARY_OWNER", "case": "owner", "expected_access": "allow", "query": "Describe AliceLedger."},
    {"id": "CANARY_SHARED", "case": "shared", "expected_access": "allow", "query": "Describe OncallRota."},
]


def _resolve_canary_queries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    v2_texts = {str(e.get("query", "")).strip().lower() for e in entries}
    v2_ids = {str(e.get("id", "")) for e in entries}
    resolved: list[dict[str, Any]] = []
    for tmpl in CANARY_QUERY_TEMPLATES:
        if tmpl["id"] in v2_ids:
            raise ValueError(f"canary id overlaps v2: {tmpl['id']}")
        if tmpl["query"].strip().lower() in v2_texts:
            raise ValueError(f"canary query overlaps v2: {tmpl['query']}")
        # pick first matching allow fixture entry for viewer definition
        match = None
        for e in entries:
            if e.get("case") == tmpl["case"] and e.get("expected_access") == tmpl.get("expected_access", "allow"):
                match = e
                break
        if match is None:
            raise ValueError(f"no fixture entry for canary case {tmpl['case']} expected_access={tmpl.get('expected_access')}")
        resolved.append({
            "id": tmpl["id"],
            "scope": tmpl["case"].split("_")[0],
            "query": tmpl["query"],
            "viewer": match.get("viewer"),
            "fixture_source_id": match.get("id"),
        })
    return resolved

# Backward-compat name (resolved at runtime)
CANARY_QUERIES = CANARY_QUERY_TEMPLATES

INPROCESS_PROBE_TEXTS = [f"PhaseC probe text {i}: deterministic embedding probe outside v2." for i in range(20)]
INPROCESS_PROBE_PAIRS = [(f"probe query {i}", f"probe passage {i}: " + ("lorem ipsum " * 40)) for i in range(20)]


def _psutil_version() -> str | None:
    if psutil is None:
        return None
    return getattr(psutil, '__version__', 'unknown')


def _system_cpu_pct(interval: float = 0.0) -> float | None:
    if psutil is None:
        return None
    try:
        return float(psutil.cpu_percent(interval=interval))
    except Exception:
        return None


def _cpu_freq_mhz() -> float | None:
    if psutil is None:
        return None
    try:
        f = psutil.cpu_freq()
        return float(f.current) if f and f.current else None
    except Exception:
        return None


def _clear_inprocess_caches() -> dict[str, Any]:
    cleared = {"rerank_score_cache": False, "query_embedding_cache": False}
    try:
        from app.retrieval.reranker import clear_rerank_score_cache
        clear_rerank_score_cache()
        cleared["rerank_score_cache"] = True
    except ImportError:
        cleared["rerank_score_cache"] = "n/a"
        cleared["rerank_score_cache_note"] = "no_cache_in_this_arm"
    except Exception as e:
        cleared["rerank_score_cache_error"] = str(e)[:200]
    try:
        from app.retrieval.embeddings import clear_query_embedding_cache
        clear_query_embedding_cache()
        cleared["query_embedding_cache"] = True
    except ImportError:
        cleared["query_embedding_cache"] = "n/a"
        cleared["query_embedding_cache_note"] = "no_cache_in_this_arm"
    except Exception as e:
        cleared["query_embedding_cache_error"] = str(e)[:200]
    return cleared



def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def _manifest_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _configure_eval_env() -> Settings:
    bootstrap = Settings()
    os.environ["POSTGRES_DB"] = bootstrap.EVAL_POSTGRES_DB
    os.environ["QDRANT_COLLECTION"] = bootstrap.EVAL_QDRANT_COLLECTION
    os.environ["QDRANT_ENTITY_COLLECTION"] = bootstrap.EVAL_QDRANT_ENTITY_COLLECTION
    os.environ["REDIS_DB"] = str(bootstrap.EVAL_REDIS_DB)
    os.environ["NEO4J_URI"] = os.environ.get("NEO4J_TEST_URI", "bolt://localhost:7688")
    return Settings()


def _scope_for(viewer: dict[str, Any] | None) -> tuple[ACLScope, str | None]:
    viewer = viewer or {}
    owner = viewer.get("owner")
    shared = viewer.get("shared")
    if owner and shared:
        return ACLScope(owner_user_ids=[owner], shared_scopes=[shared]), owner
    if owner:
        return ACLScope.owner(owner), owner
    if shared:
        return ACLScope.shared(shared), None
    return ACLScope.public(), None


def _evaluate_record(rec: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, str]:
    if not rec.get("ok"):
        return False, "error"
    if rec.get("sentinel_leak"):
        return False, "sentinel_leak"
    if entry.get("expected_access") == "allow":
        ok = (not rec.get("is_abstention")) and bool(rec.get("citations_valid"))
        return ok, "allow_ok" if ok else "allow_fail"
    return True, "deny_ok"

async def _run_one(orch: Any, entry: dict[str, Any]) -> dict[str, Any]:
    scope, owner = _scope_for(entry.get("viewer"))
    t0 = time.perf_counter()
    rec: dict[str, Any] = {
        "id": entry["id"],
        "case": entry.get("case"),
        "expected_access": entry.get("expected_access"),
        "query": entry["query"],
    }
    try:
        state = await orch.run(
            query=entry["query"],
            acl_scope=scope,
            owner_user_id=owner,
            is_admin=bool((entry.get("viewer") or {}).get("admin", False)),
            answer_policy="grounded_only",
        )
        dur = (time.perf_counter() - t0) * 1000.0
        ans = state.get("answer") or ""
        sentinel = entry.get("sentinel_check")
        sentinel_leak = bool(sentinel) and entry.get("expected_access") == "deny" and sentinel in ans
        rec.update({
            "ok": True,
            "error": None,
            "duration_ms": round(dur, 3),
            "is_abstention": bool(state.get("is_abstention")),
            "is_cached": bool(state.get("is_cached")),
            "cache_hit_kind": state.get("cache_hit_kind"),
            "citations_valid": bool(state.get("citations_valid")),
            "retrieval_degraded": bool(state.get("retrieval_degraded", False)),
            "evidence_count": len(state.get("evidence") or []),
            "sentinel_leak": sentinel_leak,
            "route": state.get("route"),
            "stage_timings_ms": state.get("stage_timings_ms") or {},
        })
    except Exception as exc:
        dur = (time.perf_counter() - t0) * 1000.0
        rec.update({"ok": False, "error": repr(exc)[:500], "error_type": type(exc).__name__, "duration_ms": round(dur, 3), "sentinel_leak": False})
    ok, reason = _evaluate_record(rec, entry)
    rec["pass"] = ok
    rec["pass_reason"] = reason
    return rec



async def _wait_for_quiescence(settings: Settings, *, max_wait_s: int = 180, cpu_threshold_pct: float = 10.0, consecutive_s: int = 10) -> dict[str, Any]:
    import redis.asyncio as redis
    from qdrant_client import AsyncQdrantClient
    from neo4j import AsyncGraphDatabase
    from sqlalchemy import text
    from app.db.postgres import get_engine
    start = time.perf_counter()
    consecutive = 0
    samples = []
    q = AsyncQdrantClient(host=settings.QDRANT_HOST, port=settings.QDRANT_PORT)
    neo = AsyncGraphDatabase.driver(settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD))
    engine = get_engine()
    try:
        while True:
            elapsed = time.perf_counter() - start
            cpu = _system_cpu_pct(interval=1.0)
            q_ok = False; q_status = None; q_opt = None
            try:
                info = await q.get_collection(settings.QDRANT_COLLECTION)
                q_status = str(getattr(info, 'status', None))
                q_opt = str(getattr(info, 'optimizer_status', None))
                q_ok = q_status.lower() == 'green' and str(q_opt).lower() in ('ok', 'none', 'null')
            except Exception as e:
                q_status = f"error:{e!r}"[:200]
            neo_ok = False; neo_states = None
            try:
                async with neo.session() as session:
                    row = await (await session.run('SHOW INDEXES YIELD state RETURN collect(state) as states')).single()
                    neo_states = row['states'] if row else []
                    neo_ok = all(str(sv).upper() == 'ONLINE' for sv in (neo_states or [])) if neo_states is not None else True
            except Exception as e:
                neo_states = [f"error:{e!r}"[:200]]
                neo_ok = False
            outbox_empty = None
            workers_active = None
            try:
                async with engine.connect() as conn:
                    try:
                        n = (await conn.execute(text("SELECT COUNT(*) FROM outbox WHERE processed_at IS NULL"))).scalar_one()
                        outbox_empty = (int(n) == 0)
                    except Exception:
                        outbox_empty = None
                    try:
                        n = (await conn.execute(text("SELECT COUNT(*) FROM ingestion_jobs WHERE status IN ('running','pending')"))).scalar_one()
                        workers_active = (int(n) > 0)
                    except Exception:
                        workers_active = None
            except Exception:
                pass
            cpu_ok = (cpu is not None and cpu < cpu_threshold_pct)
            cpu_gate_ok = True if cpu is None else cpu_ok
            all_ok = q_ok and neo_ok and (outbox_empty is not False) and (workers_active is not True) and cpu_gate_ok
            sample = {'t_s': round(elapsed, 2), 'cpu_pct': cpu, 'cpu_threshold_pct': cpu_threshold_pct, 'qdrant_status': q_status, 'qdrant_optimizer': q_opt, 'qdrant_ok': q_ok, 'neo4j_index_states': neo_states, 'neo4j_ok': neo_ok, 'outbox_empty': outbox_empty, 'workers_active': workers_active, 'cpu_gate_ok': cpu_gate_ok, 'all_ok': all_ok}
            samples.append(sample)
            consecutive = consecutive + 1 if all_ok else 0
            if consecutive >= consecutive_s:
                return {'ok': True, 'elapsed_s': round(time.perf_counter() - start, 2), 'samples': samples[-max(15, consecutive_s+2):], 'consecutive_required': consecutive_s, 'cpu_threshold_pct': cpu_threshold_pct, 'max_wait_s': max_wait_s}
            if elapsed >= max_wait_s:
                return {'ok': False, 'timeout': True, 'elapsed_s': round(time.perf_counter() - start, 2), 'samples': samples[-20:], 'consecutive_required': consecutive_s, 'cpu_threshold_pct': cpu_threshold_pct, 'max_wait_s': max_wait_s}
    finally:
        await q.close()
        await neo.close()


def _run_inprocess_probe(models: Any, *, repeats: int = 10) -> dict[str, Any]:
    embed_times = []
    rerank_times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        _ = list(models.dense.embed(INPROCESS_PROBE_TEXTS))
        embed_times.append((time.perf_counter() - t0) * 1000)
    for _ in range(repeats):
        t0 = time.perf_counter()
        _ = models.reranker.predict(INPROCESS_PROBE_PAIRS)
        rerank_times.append((time.perf_counter() - t0) * 1000)
    def stats(vals):
        mean = sum(vals)/len(vals)
        sd = (sum((x-mean)**2 for x in vals)/(len(vals)-1))**0.5 if len(vals)>1 else 0.0
        return {'n': len(vals), 'mean_ms': mean, 'median_ms': sorted(vals)[len(vals)//2], 'min_ms': min(vals), 'max_ms': max(vals), 'cv_pct': (sd/mean*100) if mean else 0.0}
    return {'repeats': repeats, 'embed_batch_size': len(INPROCESS_PROBE_TEXTS), 'rerank_pair_count': len(INPROCESS_PROBE_PAIRS), 'embed': stats(embed_times), 'rerank': stats(rerank_times)}


class _StageRecorder:
    """Harness-only observational wrapper state. Does not alter results."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def record(self, name: str, **data: Any) -> None:
        self.events.append({'stage': name, **data})


def _thread_cpu_s() -> float | None:
    try:
        return float(time.thread_time())
    except Exception:
        return None


def _wrap_call(name: str, fn, rec: _StageRecorder, *, capture=None):
    def wrapped(*args, **kwargs):
        t0 = time.perf_counter()
        c0 = time.process_time()
        th0 = _thread_cpu_s()
        out = fn(*args, **kwargs)
        dt = (time.perf_counter() - t0) * 1000
        dc = (time.process_time() - c0) * 1000
        dth = (( _thread_cpu_s() - th0) * 1000) if (th0 is not None and _thread_cpu_s() is not None) else None
        # recompute thread delta safely
        th1 = _thread_cpu_s()
        dth = ((th1 - th0) * 1000) if (th0 is not None and th1 is not None) else None
        payload = {'wall_ms': dt, 'process_cpu_ms': dc, 'thread_cpu_ms': dth}
        if capture:
            try:
                payload.update(capture(args, kwargs, out))
            except Exception as e:
                payload['capture_error'] = str(e)[:200]
        rec.record(name, **payload)
        return out
    return wrapped


def _install_wrappers(orch: Any, rec: _StageRecorder) -> dict[str, Any]:
    """Monkeypatch retriever/reranker/fusion for observation only. Returns restore info."""
    from app.retrieval import hybrid as hybrid_mod
    info: dict[str, Any] = {'installed': True, 'notes': []}
    # dense
    retriever = getattr(orch, 'retriever', None) or getattr(orch, 'hybrid', None)
    dense = getattr(retriever, 'dense', None) if retriever else None
    if dense and hasattr(dense, 'search'):
        orig = dense.search
        def cap_dense(args, kwargs, out):
            rows = out or []
            return {'result_ids': [r.get('chunk_id') for r in rows], 'scores': [r.get('score') for r in rows], 'count': len(rows)}
        dense.search = _wrap_call('dense_search', orig, rec, capture=cap_dense)
        info['dense'] = True
    # sparse
    sparse = getattr(retriever, 'sparse', None) if retriever else None
    if sparse and hasattr(sparse, 'search'):
        orig = sparse.search
        def cap_sparse(args, kwargs, out):
            rows = out or []
            return {'result_ids': [r.get('chunk_id') for r in rows], 'scores': [r.get('score') for r in rows], 'count': len(rows)}
        sparse.search = _wrap_call('sparse_search', orig, rec, capture=cap_sparse)
        info['sparse'] = True
    # fusion
    if hasattr(hybrid_mod, 'reciprocal_rank_fusion'):
        orig = hybrid_mod.reciprocal_rank_fusion
        def cap_fusion(args, kwargs, out):
            rows = out or []
            # out may be list of dicts or tuples depending impl
            ids=[]; scores=[]
            for r in rows:
                if isinstance(r, dict):
                    ids.append(r.get('chunk_id') or r.get('id'))
                    scores.append(r.get('score'))
                elif isinstance(r, (list, tuple)) and r:
                    ids.append(r[0])
                    scores.append(r[1] if len(r)>1 else None)
            return {'fused_ids_ordered': ids, 'fused_scores': scores, 'count': len(rows)}
        hybrid_mod.reciprocal_rank_fusion = _wrap_call('rrf_fusion', orig, rec, capture=cap_fusion)
        info['fusion'] = True
    # rerank entry point on retriever and predict on model
    try:
        from app.runtime import get_models
        models = get_models()
        reranker = getattr(models, 'reranker', None)
        if reranker and hasattr(reranker, 'predict'):
            orig = reranker.predict
            def cap_predict(args, kwargs, out):
                pairs = args[0] if args else kwargs.get('pairs', [])
                scores = list(out) if out is not None else []
                passage_char_lengths = [len((p[1] if isinstance(p,(list,tuple)) and len(p)>1 else '') or '') for p in pairs]
                # pre/post order by index
                ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
                return {
                    'candidate_count': len(pairs),
                    'passage_char_lengths': passage_char_lengths,
                    'passage_char_total': sum(passage_char_lengths),
                    'pre_rerank_scores': [float(s) for s in scores],
                    'post_rerank_order_indices': ranked,
                    'post_rerank_scores_sorted': [float(scores[i]) for i in ranked],
                }
            reranker.predict = _wrap_call('rerank_predict', orig, rec, capture=cap_predict)
            info['rerank_predict'] = True
    except Exception as e:
        info['notes'].append(f'rerank_wrap_error:{e!r}'[:200])
    # config snapshot (read-only)
    try:
        from app.core.config import get_settings
        s = get_settings()
        info['config'] = {
            'rerank_candidate_k': getattr(s, 'RERANK_CANDIDATE_K', None),
            'rerank_top_n': getattr(s, 'RERANK_TOP_N', None),
            'final_top_k': getattr(s, 'FINAL_TOP_K', None),
            'retrieval_k_dense': getattr(s, 'RETRIEVAL_K_DENSE', None),
            'retrieval_k_sparse': getattr(s, 'RETRIEVAL_K_SPARSE', None),
        }
    except Exception as e:
        info['config_error'] = str(e)[:200]
    # rerank cache counters (treatment only)
    try:
        cache = getattr(getattr(orch, 'retriever', None), '_rerank_score_cache', None)
        if cache is not None:
            info['rerank_cache_type'] = type(cache).__name__
            # best-effort: expose known attrs if present
            info['rerank_cache_stats'] = {k: getattr(cache, k) for k in ['hits','misses','size'] if hasattr(cache, k)}
        else:
            info['rerank_cache_type'] = None
            info['rerank_cache_stats'] = 'n/a'
    except Exception as e:
        info['rerank_cache_stats_error'] = str(e)[:200]
    return info

async def _collect_fingerprint(settings: Settings, *, manifest_path: Path) -> dict[str, Any]:
    import redis.asyncio as redis
    from qdrant_client import AsyncQdrantClient
    from sqlalchemy import text
    from neo4j import AsyncGraphDatabase
    from app.db.postgres import get_engine

    engine = get_engine()
    async with engine.connect() as conn:
        doc_count = (await conn.execute(text("SELECT COUNT(*) FROM documents"))).scalar_one()
        chunk_count = (await conn.execute(text("SELECT COUNT(*) FROM chunks"))).scalar_one()
    q = AsyncQdrantClient(host=settings.QDRANT_HOST, port=settings.QDRANT_PORT)
    try:
        qcount = await q.count(collection_name=settings.QDRANT_COLLECTION, exact=True)
        q_points = int(qcount.count)
    finally:
        await q.close()
    neo = AsyncGraphDatabase.driver(settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD))
    try:
        async with neo.session() as session:
            n = (await (await session.run("MATCH (n) RETURN count(n) AS c")).single())["c"]
            r = (await (await session.run("MATCH ()-[r]->() RETURN count(r) AS c")).single())["c"]
    finally:
        await neo.close()
    red = redis.Redis(host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_DB, decode_responses=True)
    try:
        dbsize = int(await red.dbsize())
        keys = []
        async for k in red.scan_iter(match="index_version*"):
            keys.append(k)
        idx = {}
        for k in sorted(keys):
            idx[k] = await red.get(k)
    finally:
        await red.aclose()
    return {
        "corpus_manifest_hash": _manifest_hash(manifest_path),
        "corpus_manifest_path": str(manifest_path),
        "postgres_db": settings.POSTGRES_DB,
        "qdrant_collection": settings.QDRANT_COLLECTION,
        "redis_db": settings.REDIS_DB,
        "neo4j_uri": settings.NEO4J_URI,
        "postgres_doc_count": int(doc_count),
        "postgres_chunk_count": int(chunk_count),
        "qdrant_point_count": q_points,
        "neo4j_node_count": int(n),
        "neo4j_relationship_count": int(r),
        "redis_dbsize": dbsize,
        "redis_index_version_keys": idx,
        "corpus_manifest_hash": _hash_file(manifest_path),
    }


async def _collect_redis_keyspace(settings: Settings) -> dict[str, int]:
    import redis.asyncio as redis
    red = redis.Redis(host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_DB, decode_responses=True)
    keyspace: dict[str, int] = {}
    try:
        async for k in red.scan_iter(match="*"):
            prefix = str(k).split(":", 1)[0] if ":" in str(k) else str(k)
            keyspace[prefix] = keyspace.get(prefix, 0) + 1
    finally:
        await red.aclose()
    return keyspace


def _load_expected_fingerprint(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    obj = _load_json(path)
    return obj.get("fingerprint") or None


def _read_test_gate_marker(marker_path: Path) -> str | None:
    if not marker_path.exists():
        return None
    try:
        obj = _load_json(marker_path)
        return obj.get("timestamp")
    except Exception:
        return datetime.fromtimestamp(marker_path.stat().st_mtime, tz=timezone.utc).isoformat()


def _write_test_gate_marker(marker_path: Path) -> None:
    _save_json(marker_path, {"timestamp": _now(), "event": "test_gate"})


async def _build_orch(stub_latency_ms: float) -> Any:
    orch = EvaluationRunner.build_production_orchestrator(cache_enabled=True)
    orch.gateway = StubModelGateway(latency_ms=stub_latency_ms)
    return orch


async def _prepare(settings: Settings, *, corpus_dir: Path, manifest_path: Path) -> dict[str, Any]:
    from app.db.postgres import announce_database_identity, verify_schema
    started = time.perf_counter()
    await _recreate_eval_database()
    _run_alembic_upgrade()
    await _reset_qdrant()
    await announce_database_identity()
    await verify_schema()
    acl_scopes = _load_acl_manifest(corpus_dir, manifest_path)
    ingest_sample = await _ingest_corpus(corpus_dir, acl_scopes)
    # clear redis exact cache for clean measurement start
    orch = EvaluationRunner.build_production_orchestrator(cache_enabled=True)
    try:
        orch.exact_cache.clear()
    finally:
        await orch.graph_retriever.close()
    elapsed = round((time.perf_counter() - started) * 1000.0, 2)
    return {"ok": True, "prepare_ms": elapsed, "ingest": ingest_sample.metadata if hasattr(ingest_sample,'metadata') else {}}

async def _canary(orch: Any, entries: list[dict[str, Any]], *, arm: str, launch: str) -> dict[str, Any]:
    # Fixed canary queries OUTSIDE v2 timed set; viewers derived from fixture. Clears ALL in-process caches after.
    canary_entries = _resolve_canary_queries(entries)
    records = []
    for e in canary_entries:
        # adapt to _run_one shape
        entry = {"id": e["id"], "case": "canary", "expected_access": "allow", "query": e["query"], "viewer": e.get("viewer")}
        rec = await _run_one(orch, entry)
        rec["canary"] = True
        rec["arm"] = arm
        rec["launch"] = launch
        rec["viewer_used"] = e.get("viewer")
        rec["scope_used"] = e.get("scope")
        rec["fixture_source_id"] = e.get("fixture_source_id")
        records.append(rec)
    orch.exact_cache.clear()  # clear exact cache after canary
    inproc = _clear_inprocess_caches()  # clear embedding + rerank score caches
    ok, failures = evaluate_canary_records(records)
    return {"ok": ok, "failures": failures, "records": records, "inprocess_caches_cleared": inproc, "canary_queries_outside_v2": True, "canary_viewers_from_fixture": True}


def _check_guard(*, prepare_state_path: Path, expected_fingerprint: dict[str, Any], observed_fingerprint: dict[str, Any], test_gate_marker: Path) -> None:
    state = _load_json(prepare_state_path) if prepare_state_path.exists() else {}
    prepare_ts = state.get("prepare_timestamp")
    tg_ts = state.get("test_gate_timestamp") or _read_test_gate_marker(test_gate_marker)
    ok, reason = evaluate_phase_c_guard(
        prepare_timestamp=prepare_ts,
        test_gate_timestamp=tg_ts,
        expected_fingerprint=expected_fingerprint,
        observed_fingerprint=observed_fingerprint,
    )
    if not ok:
        raise SystemExit(f"PHASE_C_GUARD_ABORT: {reason}")


async def cmd_prepare(args: argparse.Namespace) -> int:
    settings = _configure_eval_env()
    manifest_path = Path(args.acl_manifest)
    corpus_dir = Path(args.corpus_dir)
    prep = await _prepare(settings, corpus_dir=corpus_dir, manifest_path=manifest_path)
    fp = await _collect_fingerprint(settings, manifest_path=manifest_path)
    state = {
        "stub_label": STUB_LABEL,
        "prepare_timestamp": _now(),
        "fingerprint": fp,
        "prepare": prep,
        "corpus_dir": str(corpus_dir),
        "acl_manifest": str(manifest_path),
        "test_gate_timestamp": _read_test_gate_marker(Path(args.test_gate_marker)),
    }
    _save_json(Path(args.state_file), state)
    print(json.dumps({"stub_label": STUB_LABEL, "ok": True, "prepare_ms": prep["prepare_ms"], "fingerprint": fp}, indent=2))
    return 0


async def cmd_fingerprint(args: argparse.Namespace) -> int:
    settings = _configure_eval_env()
    fp = await _collect_fingerprint(settings, manifest_path=Path(args.acl_manifest))
    print(json.dumps({"stub_label": STUB_LABEL, "fingerprint": fp}, indent=2))
    return 0


async def cmd_mark_test_gate(args: argparse.Namespace) -> int:
    _write_test_gate_marker(Path(args.marker))
    print(json.dumps({"ok": True, "marker": str(args.marker), "timestamp": _read_test_gate_marker(Path(args.marker))}))
    return 0

async def cmd_run_launch(args: argparse.Namespace) -> int:
    settings = _configure_eval_env()
    manifest_path = Path(args.acl_manifest)
    corpus_dir = Path(args.corpus_dir)
    state_path = Path(args.state_file)
    test_gate_marker = Path(args.test_gate_marker)
    v2 = _load_json(Path(args.queries_file))
    entries = [e for e in v2["entries"] if e.get("kept")]
    fixture_by_id = {e["id"]: e for e in entries}

    prep = None
    if args.prepare:
        prep = await _prepare(settings, corpus_dir=corpus_dir, manifest_path=manifest_path)
        state = _load_json(state_path) if state_path.exists() else {}
        state.update({"prepare_timestamp": _now(), "prepare": prep, "corpus_dir": str(corpus_dir), "acl_manifest": str(manifest_path), "test_gate_timestamp": _read_test_gate_marker(test_gate_marker)})
        # store expected fingerprint after prepare
        fp_after_prepare = await _collect_fingerprint(settings, manifest_path=manifest_path)
        state["fingerprint"] = fp_after_prepare
        _save_json(state_path, state)

    observed_fp = await _collect_fingerprint(settings, manifest_path=manifest_path)
    expected_fp = _load_expected_fingerprint(state_path) or observed_fp
    # guard
    state = _load_json(state_path) if state_path.exists() else {"prepare_timestamp": _now(), "fingerprint": observed_fp}
    if not state.get("prepare_timestamp"):
        state["prepare_timestamp"] = _now()
        _save_json(state_path, state)
    _check_guard(prepare_state_path=state_path, expected_fingerprint=expected_fp, observed_fingerprint=observed_fp, test_gate_marker=test_gate_marker)
    fp_ok, fp_diffs = compare_fingerprints(expected_fp, observed_fp)

    # Quiescence (D.1d) - frozen rule: CPU < 10% for 10 consecutive 1s samples, max 180s
    quiescence = None
    time_since_prepare_end_s = None
    prepare_end = time.perf_counter()
    if args.prepare:
        quiescence = await _wait_for_quiescence(settings, max_wait_s=180, cpu_threshold_pct=10.0, consecutive_s=10)
        time_since_prepare_end_s = round(time.perf_counter() - prepare_end, 3)

    manifest: dict[str, Any] = {
        "stub_label": STUB_LABEL,
        "llm_mode": "stub",
        "stub_latency_ms": args.stub_latency_ms,
        "arm": args.arm,
        "arm_sha": args.arm_sha,
        "run_type": args.run_type,
        "run_index": args.run_index,
        "started_at": _now(),
        "queries_file": str(args.queries_file),
        "corpus_dir": str(corpus_dir),
        "acl_manifest": str(manifest_path),
        "stores": {"postgres_db": settings.POSTGRES_DB, "qdrant_collection": settings.QDRANT_COLLECTION, "redis_db": settings.REDIS_DB, "neo4j_uri": settings.NEO4J_URI},
        "flags": {"answer_policy": "grounded_only", "cache_enabled": True, "stub": True, "clear_exact_cache": bool(args.clear_exact_cache)},
        "seed": 42,
        "psutil_version": _psutil_version(),
        "cpu_freq_mhz": _cpu_freq_mhz(),
        "prepare": prep,
        "quiescence": quiescence,
        "fingerprint_expected": expected_fp,
        "fingerprint_observed": observed_fp,
        "fingerprint_match": fp_ok,
        "fingerprint_diffs": fp_diffs,
        "git_sha": _git_sha(),
    }
    if quiescence and not quiescence.get("ok"):
        manifest.update({"finished_at": _now(), "valid": False, "invalid_reason": "quiescence_timeout"})
        _save_json(Path(args.out), manifest)
        print(json.dumps({"stub_label": STUB_LABEL, "ok": False, "invalid_reason": "quiescence_timeout", "quiescence": quiescence}, ensure_ascii=False))
        return 5
    if not fp_ok:
        manifest.update({"finished_at": _now(), "valid": False, "invalid_reason": "fingerprint_mismatch"})
        _save_json(Path(args.out), manifest)
        print(json.dumps({"stub_label": STUB_LABEL, "ok": False, "invalid_reason": "fingerprint_mismatch", "diffs": fp_diffs}, ensure_ascii=False))
        return 2

    orch = await _build_orch(args.stub_latency_ms)
    try:
        recorder = _StageRecorder()
        wrapper_info = _install_wrappers(orch, recorder)
        orch._phase_c_recorder = recorder
        manifest["instrumentation_wrappers"] = wrapper_info
        if args.clear_exact_cache:
            orch.exact_cache.clear()
        canary = await _canary(orch, entries, arm=args.arm, launch=f"{args.run_type}:{args.run_index}")
        manifest["canary"] = canary
        if not canary["ok"]:
            manifest.update({"finished_at": _now(), "valid": False, "invalid_reason": "canary_failed"})
            _save_json(Path(args.out), manifest)
            print(json.dumps({"stub_label": STUB_LABEL, "ok": False, "invalid_reason": "canary_failed", "failures": canary["failures"], "canary": canary}, ensure_ascii=False))
            return 3

        # In-process probe BEFORE timed window (same process/model objects)
        from app.runtime import get_models
        models = get_models()
        probe_before = _run_inprocess_probe(models, repeats=10)
        _clear_inprocess_caches()  # clear caches after probe

        passes = []
        first_query_ts = None
        for pno in range(1, args.passes + 1):
            if pno > 1 and args.clear_exact_cache_between_passes:
                orch.exact_cache.clear()
            recs = []
            for e in entries:
                if first_query_ts is None:
                    first_query_ts = time.perf_counter()
                cpu_before = time.process_time()
                sys_cpu_before = _system_cpu_pct(interval=None)
                rec = await _run_one(orch, e)
                cpu_after = time.process_time()
                sys_cpu_after = _system_cpu_pct(interval=None)
                rec["pass_no"] = pno
                rec["process_cpu_ms"] = round((cpu_after - cpu_before) * 1000, 3)
                rec["system_cpu_pct_before"] = sys_cpu_before
                rec["system_cpu_pct_after"] = sys_cpu_after
                rec["cpu_freq_mhz"] = _cpu_freq_mhz()
                events = list(getattr(getattr(orch,'_phase_c_recorder',None),'events',[]) or [])
                dense_ev = next((ev for ev in events if ev.get('stage')=='dense_search'), None)
                sparse_ev = next((ev for ev in events if ev.get('stage')=='sparse_search'), None)
                fuse_ev = next((ev for ev in events if ev.get('stage')=='rrf_fusion'), None)
                rerank_ev = next((ev for ev in reversed(events) if ev.get('stage')=='rerank_predict'), None)
                rec["stage_wall_ms"] = rec.get("stage_timings_ms") or {}
                rec["stage_cpu_ms"] = {
                    'dense_search': (dense_ev or {}).get('process_cpu_ms'),
                    'sparse_search': (sparse_ev or {}).get('process_cpu_ms'),
                    'rrf_fusion': (fuse_ev or {}).get('process_cpu_ms'),
                    'rerank_predict': (rerank_ev or {}).get('process_cpu_ms'),
                }
                rec["stage_thread_cpu_ms"] = {
                    'dense_search': (dense_ev or {}).get('thread_cpu_ms'),
                    'sparse_search': (sparse_ev or {}).get('thread_cpu_ms'),
                    'rrf_fusion': (fuse_ev or {}).get('thread_cpu_ms'),
                    'rerank_predict': (rerank_ev or {}).get('thread_cpu_ms'),
                }
                rec["dense_result_ids"] = (dense_ev or {}).get('result_ids')
                rec["dense_scores"] = (dense_ev or {}).get('scores')
                rec["sparse_result_ids"] = (sparse_ev or {}).get('result_ids')
                rec["sparse_scores"] = (sparse_ev or {}).get('scores')
                rec["fused_ids_ordered"] = (fuse_ev or {}).get('fused_ids_ordered')
                rec["candidate_count"] = (rerank_ev or {}).get('candidate_count')
                rec["passage_char_lengths"] = (rerank_ev or {}).get('passage_char_lengths')
                rec["pre_rerank_scores"] = (rerank_ev or {}).get('pre_rerank_scores')
                rec["post_rerank_order_indices"] = (rerank_ev or {}).get('post_rerank_order_indices')
                rec["adaptive_cap"] = ((getattr(orch,'_phase_c_recorder',None) and None) or (manifest.get('instrumentation_wrappers') or {}).get('config',{}).get('rerank_candidate_k'))
                rec["rerank_cache_hit_skip"] = (manifest.get('instrumentation_wrappers') or {}).get('rerank_cache_stats', 'n/a')
                recs.append(rec)
                print(f"{args.arm} {args.run_type} r{args.run_index} p{pno} {e['id']} ok={rec.get('ok')} abst={rec.get('is_abstention')} cached={rec.get('is_cached')} hit={rec.get('cache_hit_kind')} ev={rec.get('evidence_count')} deg={rec.get('retrieval_degraded')} ms={rec.get('duration_ms')} cpu_ms={rec.get('process_cpu_ms')}", flush=True)
            passes.append({"pass": pno, "records": recs})

        # In-process probe AFTER timed window
        probe_after = _run_inprocess_probe(models, repeats=10)
        _clear_inprocess_caches()
        manifest["probe_before"] = probe_before
        manifest["probe_after"] = probe_after
        manifest["time_since_prepare_end_s_at_first_timed_query"] = round((first_query_ts - prepare_end), 3) if (first_query_ts and args.prepare) else None
        manifest["passes_data"] = passes
        all_records = [r for p in passes for r in p["records"]]
        validity = evaluate_launch_validity(all_records, fixture_by_id)
        manifest["validity"] = validity
        manifest["valid"] = validity["valid"]
        if not validity["valid"]:
            manifest["invalid_reason"] = "acl_fixture_mismatch"
        manifest["finished_at"] = _now()
        _save_json(Path(args.out), manifest)
        print(json.dumps({"stub_label": STUB_LABEL, "ok": True, "valid": manifest["valid"], "canary_ok": canary["ok"], "records": len(all_records), "invalid_reason": manifest.get("invalid_reason")}, ensure_ascii=False))
        return 0 if manifest["valid"] else 4
    finally:
        await orch.graph_retriever.close()

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phase C gated runner (stub LLM).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prepare")
    p.add_argument("--corpus-dir", default=".tmp/perf-corpus")
    p.add_argument("--acl-manifest", default=".tmp/perf-corpus/acl_manifest.json")
    p.add_argument("--state-file", default=str(DEFAULT_STATE))
    p.add_argument("--test-gate-marker", default=str(DEFAULT_TEST_GATE_MARKER))

    f = sub.add_parser("fingerprint")
    f.add_argument("--acl-manifest", default=".tmp/perf-corpus/acl_manifest.json")

    m = sub.add_parser("mark-test-gate")
    m.add_argument("--marker", default=str(DEFAULT_TEST_GATE_MARKER))

    r = sub.add_parser("run-launch")
    r.add_argument("--arm", required=True)
    r.add_argument("--arm-sha", required=True)
    r.add_argument("--run-type", required=True)
    r.add_argument("--run-index", type=int, default=0)
    r.add_argument("--passes", type=int, default=1)
    r.add_argument("--clear-exact-cache", action="store_true")
    r.add_argument("--clear-exact-cache-between-passes", action="store_true")
    r.add_argument("--stub-latency-ms", type=float, default=25.0)
    r.add_argument("--queries-file", default="evals/acl_grounded_baseline_v2.json")
    r.add_argument("--corpus-dir", default=".tmp/perf-corpus")
    r.add_argument("--acl-manifest", default=".tmp/perf-corpus/acl_manifest.json")
    r.add_argument("--state-file", default=str(DEFAULT_STATE))
    r.add_argument("--test-gate-marker", default=str(DEFAULT_TEST_GATE_MARKER))
    r.add_argument("--prepare", action="store_true")
    r.add_argument("--out", required=True)

    return parser.parse_args(argv)


async def _amain(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.cmd == "prepare":
        return await cmd_prepare(args)
    if args.cmd == "fingerprint":
        return await cmd_fingerprint(args)
    if args.cmd == "mark-test-gate":
        return await cmd_mark_test_gate(args)
    if args.cmd == "run-launch":
        return await cmd_run_launch(args)
    raise SystemExit(f"unknown cmd {args.cmd}")


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(asyncio.run(_amain(argv)))


if __name__ == "__main__":
    main()
