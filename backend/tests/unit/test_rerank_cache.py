from typing import Any

import pytest

from app.core.acl import ACLScope
from app.core.config import get_settings
from app.domain import Evidence, Provenance
from app.retrieval.reranker import CrossEncoderReranker, clear_rerank_score_cache


class CountingRerankerModel:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def predict(self, pairs: list[tuple[str, str]], max_length: int | None = None) -> list[float]:
        self.calls.append({"pairs": list(pairs), "max_length": max_length})
        return [float(len(query) + len(text)) for query, text in pairs]


def make_candidates(prefix: str = "passage", count: int = 4) -> list[Evidence]:
    return [
        Evidence(
            chunk_id=f"chunk_{index}",
            doc_id="doc_1",
            text=f"{prefix} {index}",
            score=0.5,
            retrieval_method="hybrid",
            provenance=Provenance.from_document("doc_1"),
        )
        for index in range(count)
    ]


@pytest.fixture(autouse=True)
def reset_cache() -> Any:
    clear_rerank_score_cache()
    yield
    clear_rerank_score_cache()


def test_rerank_scores_are_cached_for_repeated_query_and_text(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_SIZE", 64)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 4)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = make_candidates()

    first = reranker.rerank_evidence("question", candidates, top_k=2)
    second = reranker.rerank_evidence("question", candidates, top_k=2)

    assert len(model.calls) == 1
    assert len(model.calls[0]["pairs"]) == 4
    assert [item.chunk_id for item in first] == [item.chunk_id for item in second]
    assert all(item.retrieval_method == "rerank" for item in second)


def test_rerank_cache_separates_query_text_and_model(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_SIZE", 64)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 4)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = make_candidates()

    reranker.rerank_evidence("question", candidates, top_k=2)
    reranker.rerank_evidence("different question", candidates, top_k=2)
    changed = [candidates[0]] + make_candidates(prefix="other")[:3]
    reranker.rerank_evidence("question", changed, top_k=2)
    CrossEncoderReranker(model=model, model_name="alternate-model").rerank_evidence(
        "question", candidates, top_k=2
    )

    # Original query, different query, different text, different model name.
    assert len(model.calls) == 4


def test_rerank_cache_is_bounded(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_SIZE", 1)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 1)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)

    reranker.rerank_evidence("q1", make_candidates(prefix="one", count=1), top_k=1)
    reranker.rerank_evidence("q2", make_candidates(prefix="two", count=1), top_k=1)
    reranker.rerank_evidence("q1", make_candidates(prefix="one", count=1), top_k=1)

    # The first key was evicted, so the third call must hit the model again.
    assert len(model.calls) == 3


def test_rerank_preserves_evidence_acl_scope_and_identity(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", False)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = [
        Evidence(
            chunk_id="chunk_public",
            doc_id="doc_public",
            text="public passage",
            score=0.5,
            retrieval_method="hybrid",
            provenance=Provenance.from_document("user_docs/doc_public.md"),
            evidence_id="ev_public",
            path=["doc_public", "chunk_public"],
            acl_scope=ACLScope.public(),
        ),
        Evidence(
            chunk_id="chunk_shared",
            doc_id="doc_shared",
            text="shared passage",
            score=0.5,
            retrieval_method="hybrid",
            provenance=Provenance.from_document("user_docs/doc_shared.md"),
            evidence_id="ev_shared",
            acl_scope=ACLScope.shared("ops"),
        ),
    ]

    reranked = reranker.rerank_evidence("question", candidates, top_k=2)

    assert {item.chunk_id: item.acl_scope for item in reranked} == {
        "chunk_public": ACLScope.public(),
        "chunk_shared": ACLScope.shared("ops"),
    }
    assert {item.chunk_id: item.evidence_id for item in reranked} == {
        "chunk_public": "ev_public",
        "chunk_shared": "ev_shared",
    }
    assert next(item for item in reranked if item.chunk_id == "chunk_public").path == [
        "doc_public",
        "chunk_public",
    ]


def test_predict_pairs_deduplicates_batch_and_reuses_cache(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_SIZE", 64)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_LENGTH", 128)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    pairs = [("q", "alpha"), ("q", "alpha"), ("q", "beta")]

    first = reranker.predict_pairs(pairs)
    second = reranker.predict_pairs(pairs)

    assert len(model.calls) == 1
    assert model.calls[0]["pairs"] == [("q", "alpha"), ("q", "beta")]
    assert model.calls[0]["max_length"] == 128
    assert first == [float(len("q") + len("alpha"))] * 2 + [float(len("q") + len("beta"))]
    assert second == first


def test_adaptive_rerank_caps_candidates_on_cold_miss(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", False)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 10)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_CANDIDATES", 3)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = make_candidates(count=8)

    reranked = reranker.rerank_evidence("question", candidates, top_k=2)

    assert len(model.calls) == 1
    assert len(model.calls[0]["pairs"]) == 3
    assert len(reranked) == 2
    assert all(item.retrieval_method == "rerank" for item in reranked)


def test_adaptive_rerank_never_caps_below_top_k(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", False)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 10)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_CANDIDATES", 2)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = make_candidates(count=8)

    reranked = reranker.rerank_evidence("question", candidates, top_k=5)

    assert len(model.calls[0]["pairs"]) == 5
    assert len(reranked) == 5


def test_adaptive_rerank_can_be_disabled(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "RERANK_SCORE_CACHE_ENABLED", False)
    monkeypatch.setattr(get_settings(), "RERANK_MAX_CANDIDATES", 10)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_ENABLED", False)
    monkeypatch.setattr(get_settings(), "RERANK_ADAPTIVE_CANDIDATES", 3)
    model = CountingRerankerModel()
    reranker = CrossEncoderReranker(model=model)
    candidates = make_candidates(count=8)

    reranker.rerank_evidence("question", candidates, top_k=2)

    assert len(model.calls[0]["pairs"]) == 8
