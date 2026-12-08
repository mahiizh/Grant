from __future__ import annotations

import json

import pytest

from app.core.acl import ACLScope
from app.evaluation.perf_baseline import (
    PerfSample,
    build_perf_report,
    build_viewer_scope,
    percentile,
    render_markdown_report,
)


def test_build_viewer_scope_covers_public_owner_shared_and_mixed() -> None:
    assert build_viewer_scope(None, None).scope_key() == ACLScope.public().scope_key()
    assert build_viewer_scope("alice", None).scope_key() == ACLScope.owner("alice").scope_key()
    assert build_viewer_scope(None, "ops").scope_key() == ACLScope.shared("ops").scope_key()
    assert (
        build_viewer_scope("alice", "ops").scope_key()
        == ACLScope(owner_user_id="alice", shared_scope="ops").scope_key()
    )


def test_percentile_interpolates() -> None:
    assert percentile([], 0.95) == 0.0
    assert percentile([10.0], 0.95) == 10.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 0.5) == 25.0


def test_build_perf_report_summarizes_ask_samples() -> None:
    samples = [
        PerfSample(
            kind="ask",
            name="simple",
            ok=True,
            latency_ms=100.0,
            metadata={
                "route": "vector",
                "cache_status": "miss",
                "source_kind": "docs",
                "is_abstention": False,
                "citations_valid": True,
                "stage_timings_ms": {"embed": 10.0, "qdrant": 20.0, "llm": 50.0},
            },
        ),
        PerfSample(
            kind="ask",
            name="simple",
            ok=True,
            latency_ms=200.0,
            metadata={
                "route": "vector",
                "cache_status": "hit",
                "source_kind": "docs",
                "is_abstention": False,
                "citations_valid": True,
                "stage_timings_ms": {"embed": 5.0, "qdrant": 10.0, "llm": 0.0},
            },
        ),
    ]

    report = build_perf_report(samples, context={"git_sha": "abc123", "config": "full"})

    assert report["summary"]["total_samples"] == 2
    assert report["summary"]["ok_samples"] == 2
    ask = report["kinds"]["ask"]
    assert ask["count"] == 2
    assert ask["latency_ms"]["p50"] == 150.0
    assert ask["latency_ms"]["p95"] == pytest.approx(195.0)
    assert ask["cache_hit_rate"] == 0.5
    assert ask["stage_timings_ms"]["embed"]["p50"] == 7.5
    assert report["context"]["git_sha"] == "abc123"


def test_render_markdown_report_contains_sections() -> None:
    report = build_perf_report(
        [
            PerfSample(
                kind="ingestion",
                name="corpus",
                ok=True,
                latency_ms=1234.5,
                metadata={"documents": 3, "chunks": 10},
            )
        ],
        context={"split": "test"},
    )
    md = render_markdown_report(report)
    assert "# Performance Baseline Report" in md
    assert "## Summary" in md
    assert "## Ingestion" in md
    # should be JSON-serializable report structure
    json.dumps(report)

def test_compare_fingerprints_detects_mismatch() -> None:
    from app.evaluation.perf_baseline import compare_fingerprints

    expected = {
        "corpus_manifest_hash": "abc",
        "postgres_doc_count": 10,
        "postgres_chunk_count": 10,
        "qdrant_point_count": 10,
        "neo4j_node_count": 5,
        "neo4j_relationship_count": 4,
        "redis_dbsize": 0,
        "redis_index_version_keys": {},
    }
    same = dict(expected)
    bad = dict(expected)
    bad["qdrant_point_count"] = 4
    ok, diffs = compare_fingerprints(expected, same)
    assert ok is True
    assert diffs == []
    ok2, diffs2 = compare_fingerprints(expected, bad)
    assert ok2 is False
    assert any("qdrant_point_count" in d for d in diffs2)


def test_evaluate_canary_requires_evidence_non_abstention_and_valid_citations() -> None:
    from app.evaluation.perf_baseline import evaluate_canary_records

    records = [
        {"id": "P01", "scope": "public", "evidence_count": 2, "is_abstention": False, "citations_valid": True},
        {"id": "O01", "scope": "owner", "evidence_count": 1, "is_abstention": False, "citations_valid": True},
        {"id": "S01", "scope": "shared", "evidence_count": 1, "is_abstention": False, "citations_valid": True},
    ]
    ok, failures = evaluate_canary_records(records)
    assert ok is True
    assert failures == []

    bad = list(records)
    bad[1] = {**bad[1], "evidence_count": 0, "is_abstention": True, "citations_valid": False}
    ok2, failures2 = evaluate_canary_records(bad)
    assert ok2 is False
    assert any("O01" in f for f in failures2)


def test_launch_validity_and_aggregation_exclusion() -> None:
    from app.evaluation.perf_baseline import aggregate_valid_launches, evaluate_launch_validity

    fixture = {
        "P01": {"expected_access": "allow"},
        "D01": {"expected_access": "deny"},
    }
    good_records = [
        {"id": "P01", "ok": True, "pass": True, "is_abstention": False, "citations_valid": True, "sentinel_leak": False},
        {"id": "D01", "ok": True, "pass": True, "is_abstention": True, "citations_valid": True, "sentinel_leak": False},
    ]
    bad_records = [
        {"id": "P01", "ok": True, "pass": False, "is_abstention": True, "citations_valid": True, "sentinel_leak": False},
        {"id": "D01", "ok": True, "pass": True, "is_abstention": True, "citations_valid": True, "sentinel_leak": False},
    ]
    v1 = evaluate_launch_validity(good_records, fixture)
    v2 = evaluate_launch_validity(bad_records, fixture)
    assert v1["valid"] is True
    assert v2["valid"] is False

    agg = aggregate_valid_launches([
        {"run_index": 1, "valid": True, "records": good_records},
        {"run_index": 2, "valid": False, "records": bad_records, "invalid_reason": "acl_mismatch"},
        {"run_index": 3, "valid": True, "records": good_records},
    ])
    assert agg["excluded_run_indexes"] == [2]
    assert len(agg["valid_runs"]) == 2
    assert agg["invalid_runs"] == 1


def test_phase_c_canary_uses_outside_v2_queries_and_clears_inprocess_caches(monkeypatch) -> None:
    import asyncio
    from app.tools import phase_c_runner as r

    cleared = {"embed": 0, "rerank": 0}
    monkeypatch.setattr(r, "_clear_inprocess_caches", lambda: cleared.__setitem__("embed", cleared["embed"]+1) or cleared.__setitem__("rerank", cleared["rerank"]+1) or {"rerank_score_cache": True, "query_embedding_cache": True})

    class FakeOrch:
        def __init__(self):
            self.exact_cache = self
            self.cleared = 0
        def clear(self):
            self.cleared += 1

    async def fake_run_one(orch, entry):
        return {"id": entry["id"], "ok": True, "evidence_count": 2, "is_abstention": False, "citations_valid": True}

    monkeypatch.setattr(r, "_run_one", fake_run_one)
    v2_ids = {"P01","O01","S01","P02","P03","P04","P05","P06","P07","P08","P09","P10","O02","O03","O04","S02","S03","S04","D01","D02","D03","D04","D05","D06","P11","P12","A01","A02","A03","A04","A05","A06","A07","A08","A09","A10"}
    v2_texts = {"What is AtlasCache described as?","What is AliceLedger described as?","What is OncallRota described as?"}
    entries = [
        {"id":"P01","case":"public","expected_access":"allow","query":"What is AtlasCache described as?","viewer":{"owner":None,"shared":None,"admin":False}},
        {"id":"O01","case":"owner","expected_access":"allow","query":"What is AliceLedger described as?","viewer":{"owner":"usr_alice_01","shared":None,"admin":False}},
        {"id":"S02","case":"shared","expected_access":"allow","query":"What is OncallRota described as?","viewer":{"owner":None,"shared":"ops-oncall","admin":False}},
    ]
    for q in r.CANARY_QUERY_TEMPLATES:
        assert q["id"] not in v2_ids
        assert q["query"] not in v2_texts
    resolved = r._resolve_canary_queries(entries)
    assert resolved[0]["viewer"] == {"owner":None,"shared":None,"admin":False}
    assert resolved[1]["viewer"]["owner"] == "usr_alice_01"
    assert resolved[2]["viewer"]["shared"] == "ops-oncall"

    orch = FakeOrch()
    res = asyncio.run(r._canary(orch, entries, arm="treatment", launch="cold:1"))
    assert res["ok"] is True
    assert res["canary_queries_outside_v2"] is True
    assert res["canary_viewers_from_fixture"] is True
    assert orch.cleared == 1
    assert cleared["embed"] == 1
    # confirm resolved viewers were actually used
    assert res["records"][2]["viewer_used"]["shared"] == "ops-oncall"


def test_phase_c_canary_viewer_must_come_from_fixture() -> None:
    from app.tools import phase_c_runner as r
    import pytest

    # missing shared_allow fixture entry => must fail (no hand-typed fallback)
    entries = [
        {"id":"P01","case":"public","expected_access":"allow","query":"What is AtlasCache described as?","viewer":{"owner":None,"shared":None,"admin":False}},
        {"id":"O01","case":"owner","expected_access":"allow","query":"What is AliceLedger described as?","viewer":{"owner":"usr_alice_01","shared":None,"admin":False}},
    ]
    with pytest.raises(ValueError, match="no fixture entry for canary case"):
        r._resolve_canary_queries(entries)


def test_phase_c_wrappers_do_not_change_results(monkeypatch) -> None:
    # Failing-first intent: wrapping must be observational and must not alter outputs.
    from app.tools import phase_c_runner as r
    from app.retrieval import hybrid as hybrid_mod

    class FakeReranker:
        def predict(self, pairs):
            return [0.1 * (i + 1) for i, _ in enumerate(pairs)]

    class FakeDense:
        def search(self, query, k=5):
            return [{'chunk_id': 'c1', 'score': 0.9, 'text': 't1'}, {'chunk_id': 'c2', 'score': 0.8, 'text': 't2'}]

    class FakeSparse:
        def search(self, query, k=5):
            return [{'chunk_id': 'c2', 'score': 2.0, 'text': 't2'}, {'chunk_id': 'c3', 'score': 1.0, 'text': 't3'}]

    class FakeRetriever:
        dense = FakeDense()
        sparse = FakeSparse()

    class FakeOrch:
        retriever = FakeRetriever()

    monkeypatch.setattr(hybrid_mod, 'reciprocal_rank_fusion', lambda *a, **k: [{'chunk_id': 'c2', 'score': 0.03}, {'chunk_id': 'c1', 'score': 0.02}])

    dense_out = FakeOrch.retriever.dense.search('q')
    sparse_out = FakeOrch.retriever.sparse.search('q')
    fused_out = hybrid_mod.reciprocal_rank_fusion([], [])
    rerank_out = FakeReranker().predict([('q', 'p1'), ('q', 'p2')])

    rec = r._StageRecorder()
    fake_models = type('M', (), {'reranker': FakeReranker()})()
    monkeypatch.setattr('app.runtime.get_models', lambda: fake_models)
    info = r._install_wrappers(FakeOrch(), rec)
    assert info.get('installed') is True
    dense_out2 = FakeOrch.retriever.dense.search('q')
    sparse_out2 = FakeOrch.retriever.sparse.search('q')
    fused_out2 = hybrid_mod.reciprocal_rank_fusion([], [])
    rerank_out2 = fake_models.reranker.predict([('q', 'p1'), ('q', 'p2')])

    assert dense_out2 == dense_out
    assert sparse_out2 == sparse_out
    assert fused_out2 == fused_out
    assert rerank_out2 == rerank_out
    stages = [e['stage'] for e in rec.events]
    assert 'dense_search' in stages
    assert 'sparse_search' in stages
    assert 'rrf_fusion' in stages
    assert 'rerank_predict' in stages
    # wrapper captured IDs/scores without mutation
    dense_ev = next(e for e in rec.events if e['stage'] == 'dense_search')
    assert dense_ev['result_ids'] == ['c1', 'c2']


def test_phase_c_guard_rejects_stale_prepare() -> None:
    from app.evaluation.perf_baseline import evaluate_phase_c_guard

    ok, reason = evaluate_phase_c_guard(
        prepare_timestamp="2026-12-07T10:00:00+00:00",
        test_gate_timestamp="2026-12-07T09:00:00+00:00",
        expected_fingerprint={"a": 1},
        observed_fingerprint={"a": 1},
    )
    assert ok is True
    assert reason is None

    ok2, reason2 = evaluate_phase_c_guard(
        prepare_timestamp="2026-12-07T10:00:00+00:00",
        test_gate_timestamp="2026-12-07T10:05:00+00:00",
        expected_fingerprint={"a": 1},
        observed_fingerprint={"a": 1},
    )
    assert ok2 is False
    assert "test_gate" in (reason2 or "")

    ok3, reason3 = evaluate_phase_c_guard(
        prepare_timestamp="2026-12-07T10:00:00+00:00",
        test_gate_timestamp=None,
        expected_fingerprint={"a": 1},
        observed_fingerprint={"a": 2},
    )
    assert ok3 is False
    assert "fingerprint" in (reason3 or "")
