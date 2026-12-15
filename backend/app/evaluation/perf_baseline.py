"""Pure aggregation/reporting helpers for performance baselines.

This module has no store/model dependencies so unit tests can validate report
shape and math without loading the full RAG stack.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.acl import ACLScope


def build_viewer_scope(owner_user_id: str | None, shared_scope: str | None) -> ACLScope:
    """Build the ACL scope used by a performance baseline viewer."""
    if owner_user_id and shared_scope:
        return ACLScope(owner_user_id=owner_user_id, shared_scope=shared_scope)
    if owner_user_id:
        return ACLScope.owner(owner_user_id)
    if shared_scope:
        return ACLScope.shared(shared_scope)
    return ACLScope.public()


@dataclass
class PerfSample:
    """One measured operation in a performance baseline run."""

    kind: str
    name: str
    ok: bool
    latency_ms: float
    metadata: dict[str, Any] = field(default_factory=dict)


def percentile(values: list[float], fraction: float) -> float:
    """Linearly interpolated percentile with fraction in [0, 1]."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[lower], 2)
    weight = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * weight, 2)


def _latency_summary(values: list[float]) -> dict[str, float]:
    return {
        "count": float(len(values)),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "min": round(min(values), 2) if values else 0.0,
        "max": round(max(values), 2) if values else 0.0,
        "mean": round(sum(values) / len(values), 2) if values else 0.0,
    }


def _rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def _summarize_ask(samples: list[PerfSample]) -> dict[str, Any]:
    latencies = [s.latency_ms for s in samples]
    ok_samples = [s for s in samples if s.ok]
    cache_hits = sum(1 for s in samples if str(s.metadata.get("cache_status")) == "hit")
    answer_cache_hits = sum(
        1
        for s in samples
        if str(s.metadata.get("cache_status")) == "hit"
        and str(s.metadata.get("cache_hit_kind") or "answer") == "answer"
    )
    abstention_cache_hits = sum(
        1
        for s in samples
        if str(s.metadata.get("cache_status")) == "hit"
        and str(s.metadata.get("cache_hit_kind")) == "abstention"
    )
    abstentions = sum(1 for s in samples if bool(s.metadata.get("is_abstention")))
    citations_valid = sum(1 for s in samples if bool(s.metadata.get("citations_valid")))
    retrieval_degraded = sum(1 for s in samples if bool(s.metadata.get("retrieval_degraded")))
    source_kinds: dict[str, int] = {}
    routes: dict[str, int] = {}
    stage_values: dict[str, list[float]] = {}
    for s in samples:
        source_kind = str(s.metadata.get("source_kind", "unknown"))
        source_kinds[source_kind] = source_kinds.get(source_kind, 0) + 1
        route = str(s.metadata.get("route", "unknown"))
        routes[route] = routes.get(route, 0) + 1
        timings = s.metadata.get("stage_timings_ms") or {}
        if isinstance(timings, dict):
            for stage, value in timings.items():
                try:
                    stage_values.setdefault(str(stage), []).append(float(value))
                except (TypeError, ValueError):
                    continue
    return {
        "count": len(samples),
        "ok_count": len(ok_samples),
        "error_count": len(samples) - len(ok_samples),
        "latency_ms": _latency_summary(latencies),
        "cache_hit_rate": _rate(cache_hits, len(samples)),
        "answer_cache_hit_rate": _rate(answer_cache_hits, len(samples)),
        "abstention_cache_hit_rate": _rate(abstention_cache_hits, len(samples)),
        "abstention_rate": _rate(abstentions, len(samples)),
        "citation_valid_rate": _rate(citations_valid, len(samples)),
        "retrieval_degraded_count": retrieval_degraded,
        "retrieval_degraded_rate": _rate(retrieval_degraded, len(samples)),
        "source_kinds": dict(sorted(source_kinds.items())),
        "routes": dict(sorted(routes.items())),
        "stage_timings_ms": {
            stage: _latency_summary(values) for stage, values in sorted(stage_values.items())
        },
    }


def _summarize_generic(samples: list[PerfSample]) -> dict[str, Any]:
    latencies = [s.latency_ms for s in samples]
    ok_samples = [s for s in samples if s.ok]
    # Aggregate numeric metadata fields where present.
    numeric_fields: dict[str, list[float]] = {}
    for sample in samples:
        for key, value in sample.metadata.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                numeric_fields.setdefault(key, []).append(float(value))
    return {
        "count": len(samples),
        "ok_count": len(ok_samples),
        "error_count": len(samples) - len(ok_samples),
        "latency_ms": _latency_summary(latencies),
        "numeric_metadata": {
            key: _latency_summary(values) for key, values in sorted(numeric_fields.items())
        },
    }


def build_perf_report(
    samples: list[PerfSample],
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable performance report."""
    kinds: dict[str, list[PerfSample]] = {}
    for sample in samples:
        kinds.setdefault(sample.kind, []).append(sample)

    kind_reports: dict[str, Any] = {}
    for kind, items in sorted(kinds.items()):
        if kind == "ask":
            kind_reports[kind] = _summarize_ask(items)
        else:
            kind_reports[kind] = _summarize_generic(items)

    all_latencies = [s.latency_ms for s in samples]
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "context": dict(context or {}),
        "summary": {
            "total_samples": len(samples),
            "ok_samples": sum(1 for s in samples if s.ok),
            "error_samples": sum(1 for s in samples if not s.ok),
            "latency_ms": _latency_summary(all_latencies),
            "kinds": sorted(kinds.keys()),
        },
        "kinds": kind_reports,
        "samples": [asdict(s) for s in samples],
    }
    return report


def _fmt_ms(value: Any) -> str:
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "n/a"


def compare_fingerprints(
    expected: dict[str, Any], observed: dict[str, Any]
) -> tuple[bool, list[str]]:
    """Compare store/corpus fingerprints; return (ok, diffs)."""
    diffs: list[str] = []
    keys = sorted(set(expected) | set(observed))
    for key in keys:
        if expected.get(key) != observed.get(key):
            diffs.append(f"{key}: expected={expected.get(key)!r} observed={observed.get(key)!r}")
    return (len(diffs) == 0, diffs)


def evaluate_canary_records(records: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Canary pass requires evidence_count>=1, non-abstention, valid citations."""
    failures: list[str] = []
    for rec in records:
        rid = rec.get("id", "?")
        if int(rec.get("evidence_count") or 0) < 1:
            failures.append(f"{rid}: evidence_count<1")
        if bool(rec.get("is_abstention")):
            failures.append(f"{rid}: is_abstention")
        if not bool(rec.get("citations_valid")):
            failures.append(f"{rid}: citations_invalid")
    return (len(failures) == 0, failures)


def evaluate_launch_validity(
    records: list[dict[str, Any]], fixture_by_id: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """A launch is valid only when ACL/fixture pass expectations match for all records."""
    mismatches: list[str] = []
    for rec in records:
        rid = str(rec.get("id") or "")
        expected = fixture_by_id.get(rid, {})
        if not bool(rec.get("pass")):
            mismatches.append(f"{rid}:pass={rec.get('pass')} reason={rec.get('pass_reason')}")
        if expected.get("expected_access") == "deny" and rec.get("sentinel_leak"):
            mismatches.append(f"{rid}:sentinel_leak")
        if not rec.get("ok"):
            mismatches.append(f"{rid}:error={rec.get('error')}")
    return {"valid": len(mismatches) == 0, "mismatches": mismatches}


def aggregate_valid_launches(launches: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [launch for launch in launches if launch.get("valid")]
    invalid = [launch for launch in launches if not launch.get("valid")]
    return {
        "valid_runs": valid,
        "invalid_runs": len(invalid),
        "excluded_run_indexes": [launch.get("run_index") for launch in invalid],
        "invalid_launches": [
            {
                "run_index": launch.get("run_index"),
                "reason": launch.get("invalid_reason"),
                "mismatches": launch.get("mismatches"),
            }
            for launch in invalid
        ],
    }


def evaluate_phase_c_guard(
    *,
    prepare_timestamp: str | None,
    test_gate_timestamp: str | None,
    expected_fingerprint: dict[str, Any] | None,
    observed_fingerprint: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Refuse Phase C when stores/fingerprint are stale or test-gate ran after prepare."""
    if not prepare_timestamp:
        return False, "missing_prepare_timestamp"
    if test_gate_timestamp and str(test_gate_timestamp) > str(prepare_timestamp):
        return (
            False,
            f"test_gate_ran_after_prepare test_gate={test_gate_timestamp} prepare={prepare_timestamp}",
        )
    if expected_fingerprint is not None and observed_fingerprint is not None:
        ok, diffs = compare_fingerprints(expected_fingerprint, observed_fingerprint)
        if not ok:
            return False, "fingerprint_mismatch: " + "; ".join(diffs[:8])
    return True, None


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a compact human-readable Markdown report."""
    lines: list[str] = []
    ctx = report.get("context") or {}
    stub_label = ctx.get("stub_label") or report.get("stub_label")
    if stub_label:
        lines.append(str(stub_label))
    lines.extend(["# Performance Baseline Report", ""])
    lines.append(f"Generated: {report.get('generated_at', 'unknown')}")
    context = report.get("context") or {}
    if context:
        lines.extend(["", "## Context", ""])
        for key, value in sorted(context.items()):
            lines.append(f"- **{key}**: {value}")

    summary = report.get("summary") or {}
    latency = summary.get("latency_ms") or {}
    lines.extend(
        [
            "",
            "## Summary",
            "",
            f"- Total samples: {summary.get('total_samples', 0)}",
            f"- OK samples: {summary.get('ok_samples', 0)}",
            f"- Error samples: {summary.get('error_samples', 0)}",
            f"- Overall latency p50/p95/p99 (ms): {_fmt_ms(latency.get('p50'))} / {_fmt_ms(latency.get('p95'))} / {_fmt_ms(latency.get('p99'))}",
            "",
        ]
    )

    kinds = report.get("kinds") or {}
    for kind, data in kinds.items():
        lines.extend([f"## {kind.title()}", ""])
        lat = data.get("latency_ms") or {}
        lines.append(
            f"- Count: {data.get('count', 0)} (ok={data.get('ok_count', 0)}, errors={data.get('error_count', 0)})"
        )
        lines.append(
            f"- Latency p50/p95/p99 (ms): {_fmt_ms(lat.get('p50'))} / {_fmt_ms(lat.get('p95'))} / {_fmt_ms(lat.get('p99'))}"
        )
        if kind == "ask":
            lines.append(f"- Cache hit rate: {data.get('cache_hit_rate', 0.0)}")
            lines.append(f"- Abstention rate: {data.get('abstention_rate', 0.0)}")
            lines.append(f"- Citation valid rate: {data.get('citation_valid_rate', 0.0)}")
            routes = data.get("routes") or {}
            if routes:
                lines.append(f"- Routes: {routes}")
            stages = data.get("stage_timings_ms") or {}
            if stages:
                lines.extend(
                    [
                        "",
                        "### Ask Stage Timings (ms)",
                        "",
                        "| Stage | p50 | p95 | p99 | mean |",
                        "|---|---:|---:|---:|---:|",
                    ]
                )
                for stage, stats in stages.items():
                    lines.append(
                        f"| {stage} | {_fmt_ms(stats.get('p50'))} | {_fmt_ms(stats.get('p95'))} | {_fmt_ms(stats.get('p99'))} | {_fmt_ms(stats.get('mean'))} |"
                    )
        numeric = data.get("numeric_metadata") or {}
        if numeric:
            lines.extend(
                [
                    "",
                    "### Numeric Metadata",
                    "",
                    "| Field | p50 | p95 | p99 | mean |",
                    "|---|---:|---:|---:|---:|",
                ]
            )
            for field, stats in numeric.items():
                lines.append(
                    f"| {field} | {_fmt_ms(stats.get('p50'))} | {_fmt_ms(stats.get('p95'))} | {_fmt_ms(stats.get('p99'))} | {_fmt_ms(stats.get('mean'))} |"
                )
        lines.append("")

    lines.extend(
        [
            "## Caveats",
            "",
            "- This is a baseline report, not a Cognee parity claim.",
            "- Compare only runs with the same corpus, query set, models, stores, and config.",
            "- ACL/citation correctness gates must remain green regardless of performance results.",
            "",
        ]
    )
    return "\n".join(lines)
