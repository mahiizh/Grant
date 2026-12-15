"""RED-TDD tests for the golden-set ACL/zero-leak gate (Audit item #12)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.core.acl import ACLScope
from app.evaluation.datasets import GoldenDataset, GoldenQuestion, evaluate_acl_visibility
from app.evaluation.runner import BenchmarkReport, EvaluationRunner, acl_gate_failed

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FIXTURE = _REPO_ROOT / "evals" / "golden" / "acl_smoke.jsonl"


def _question(**overrides: Any) -> GoldenQuestion:
    data: dict[str, Any] = {
        "id": "acl_smoke_1",
        "category": "fact",
        "cluster_id": "acl_smoke",
        "split": "test",
        "query": "What does the runbook say?",
        "optimal_strategy": "vector",
    }
    data.update(overrides)
    return GoldenQuestion.model_validate(data)


def test_zero_leak_gate_flags_hidden_doc() -> None:
    question = _question(expected_hidden_doc_ids=["doc_secret_1"])
    result = evaluate_acl_visibility(question, ["doc_public_1", "doc_secret_1"])
    assert result.leaked_doc_ids == ("doc_secret_1",)
    assert not result.passed


def test_zero_leak_gate_requires_expected_visible_doc() -> None:
    question = _question(
        expected_visible_doc_ids=["doc_public_1"],
        expected_hidden_doc_ids=["doc_secret_1"],
    )
    result = evaluate_acl_visibility(question, ["doc_secret_2"])
    assert result.missing_visible_doc_ids == ("doc_public_1",)
    assert not result.passed


def test_zero_leak_gate_passes_when_visibility_matches() -> None:
    question = _question(
        expected_visible_doc_ids=["doc_public_1"],
        expected_hidden_doc_ids=["doc_secret_1"],
    )
    result = evaluate_acl_visibility(question, ["doc_public_1"])
    assert result.passed


def test_checked_in_golden_fixture_carries_acl_fields() -> None:
    dataset = GoldenDataset.load_from_jsonl(_FIXTURE)
    rows = [q for q in dataset.questions if q.split == "test"]
    assert rows, "golden fixture must contain a test split row"
    assert all(q.expected_visible_doc_ids for q in rows)
    assert all(q.expected_hidden_doc_ids for q in rows)


def test_checked_in_golden_fixture_covers_viewers_and_leak_types() -> None:
    rows = [q for q in GoldenDataset.load_from_jsonl(_FIXTURE).questions if q.split == "test"]

    callers = {
        (q.caller_owner_user_id, q.caller_shared_scope)
        for q in rows
        if q.caller_owner_user_id or q.caller_shared_scope
    }
    assert ("usr_alice_01", None) in callers, "missing viewer A"
    assert ("usr_bob_02", None) in callers, "missing viewer B"
    assert ("usr_bob_02", "shared-operations") in callers, "missing G member"
    assert ("usr_public_99", None) in callers, "missing public caller"

    clusters = {q.cluster_id for q in rows}
    for finding in ("1", "2", "4", "10"):
        assert any(cluster.startswith(f"acl_leak_{finding}_") for cluster in clusters), (
            f"missing zero-leak coverage for audit finding #{finding}"
        )


def test_runner_uses_golden_row_caller_scope() -> None:
    captured: dict[str, Any] = {}

    class FakeGateway:
        max_run_budget = 1.0
        total_spent_usd = 0.0
        total_calls = 0
        cache_hits = 0

        def reset_usage(self) -> None:
            return None

    async def fake_run(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "evidence": [],
            "route": "vector",
            "rewritten_query": kwargs["query"],
            "answer": "",
            "latency_ms": 1.0,
            "retrieval_latency_ms": 1.0,
            "cost_usd": 0.0,
            "is_cached": False,
            "is_abstention": False,
            "citations_valid": True,
        }

    orchestrator = SimpleNamespace(run=fake_run, gateway=FakeGateway())
    runner = EvaluationRunner(orchestrator=orchestrator)  # type: ignore[arg-type]
    dataset = GoldenDataset(
        [
            _question(
                caller_owner_user_id="usr_bob_02",
                caller_shared_scope="shared-operations",
            )
        ]
    )

    report = asyncio.run(runner.run_benchmark(dataset, split="test"))

    assert captured["is_admin"] is False
    assert captured["owner_user_id"] == "usr_bob_02"
    assert captured["acl_scope"] == ACLScope(
        owner_user_id="usr_bob_02", shared_scope="shared-operations"
    )
    assert report.total_questions == 1


def test_runner_preserves_admin_rows_without_caller_scope() -> None:
    captured: dict[str, Any] = {}

    class FakeGateway:
        max_run_budget = 1.0
        total_spent_usd = 0.0
        total_calls = 0
        cache_hits = 0

        def reset_usage(self) -> None:
            return None

    async def fake_run(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "evidence": [],
            "route": "vector",
            "rewritten_query": kwargs["query"],
            "answer": "",
            "latency_ms": 1.0,
            "retrieval_latency_ms": 1.0,
            "cost_usd": 0.0,
            "is_cached": False,
            "is_abstention": False,
            "citations_valid": True,
        }

    orchestrator = SimpleNamespace(run=fake_run, gateway=FakeGateway())
    runner = EvaluationRunner(orchestrator=orchestrator)  # type: ignore[arg-type]
    dataset = GoldenDataset([_question()])

    asyncio.run(runner.run_benchmark(dataset, split="test"))

    assert captured["is_admin"] is True
    assert captured["acl_scope"] == ACLScope.public()


def test_runner_scores_zero_leak_per_question() -> None:
    question = _question(
        expected_visible_doc_ids=["doc_public_1"],
        expected_hidden_doc_ids=["doc_secret_1"],
    )
    evidence = [
        SimpleNamespace(
            chunk_id="chk_public_1",
            doc_id="doc_public_1",
            text="public",
            score=1.0,
            retrieval_method="dense",
            path=[],
        ),
        SimpleNamespace(
            chunk_id="chk_secret_1",
            doc_id="doc_secret_1",
            text="secret",
            score=1.0,
            retrieval_method="dense",
            path=[],
        ),
    ]
    state: dict[str, Any] = {"evidence": evidence}

    row = EvaluationRunner._score_question(question, state)  # type: ignore[arg-type]

    assert row["acl_gate"]["checked"] is True
    assert row["acl_gate"]["passed"] is False
    assert row["acl_gate"]["leaked_doc_ids"] == ["doc_secret_1"]
    assert row["acl_gate"]["missing_visible_doc_ids"] == []


def test_acl_gate_failure_controls_gate_exit_status() -> None:
    passing = BenchmarkReport(total_questions=1, overall_router_accuracy=1.0)
    failing = BenchmarkReport(
        total_questions=1,
        overall_router_accuracy=1.0,
        acl_gate_passed=False,
        acl_gate_failures=[{"id": "acl_smoke_1"}],
    )

    assert acl_gate_failed(passing) is False
    assert acl_gate_failed(failing) is True
