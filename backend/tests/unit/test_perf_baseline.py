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