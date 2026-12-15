import asyncio
from typing import Any

import pytest

from app.core.acl import ACLScope
from app.retrieval.hybrid import HybridRetriever


class _SlowRetriever:
    def __init__(self, delay: float, results: list[tuple[str, float, dict[str, Any]]]):
        self.delay = delay
        self.results = results
        self.started = 0.0
        self.finished = 0.0

    async def search(self, query: str, top_k: int = 10, filter_criteria: Any = None):
        self.started = asyncio.get_running_loop().time()
        await asyncio.sleep(self.delay)
        self.finished = asyncio.get_running_loop().time()
        return list(self.results)


@pytest.mark.anyio
async def test_hybrid_search_runs_dense_and_sparse_concurrently(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        "app.retrieval.hybrid.get_settings",
        lambda: type(
            "S",
            (),
            {
                "RRF_K": 60,
                "HYBRID_PREFETCH_MULTIPLIER": 5,
                "RERANK_TIMEOUT_SECONDS": 5.0,
                "RERANK_ENABLED": False,
                "RERANK_MAX_CANDIDATES": 10,
                "RERANK_MAX_LENGTH": 256,
                "RERANK_ADAPTIVE_ENABLED": True,
                "RERANK_ADAPTIVE_CANDIDATES": 6,
            },
        )(),
    )
    payload = {
        "chunk_id": "c1",
        "doc_id": "d1",
        "text": "hello",
        "provenance": "p",
        "acl_scope": ACLScope.public().model_dump(mode="json"),
    }
    dense = _SlowRetriever(0.05, [("c1", 0.9, payload)])
    sparse = _SlowRetriever(0.05, [("c1", 0.8, payload)])
    hybrid = HybridRetriever(dense_retriever=dense, bm25_retriever=sparse, reranker=object())
    hybrid.rrf_k = 60
    hybrid.prefetch_multiplier = 5
    hybrid.rerank_timeout_seconds = 5.0

    started = asyncio.get_running_loop().time()
    results = await hybrid.search("q", top_k=1, rerank=False)
    elapsed = asyncio.get_running_loop().time() - started

    assert len(results) == 1
    assert dense.started > 0 and sparse.started > 0
    assert max(dense.started, sparse.started) < min(dense.finished, sparse.finished)
    assert elapsed < 0.09


def test_hybrid_retriever_shares_qdrant_client(monkeypatch: Any) -> None:
    shared = object()

    class FakeDense:
        def __init__(self, client: Any = None) -> None:
            self.client = client

    class FakeSparse:
        def __init__(self, client: Any = None) -> None:
            self.client = client

    monkeypatch.setattr("app.retrieval.hybrid.DenseRetriever", FakeDense)
    monkeypatch.setattr("app.retrieval.hybrid.BM25Retriever", FakeSparse)
    monkeypatch.setattr("app.retrieval.hybrid.get_reranker", lambda: object())
    monkeypatch.setattr(
        "app.retrieval.hybrid.get_settings",
        lambda: type(
            "S",
            (),
            {
                "RRF_K": 60,
                "HYBRID_PREFETCH_MULTIPLIER": 5,
                "RERANK_TIMEOUT_SECONDS": 5.0,
            },
        )(),
    )

    hybrid = HybridRetriever(client=shared)
    assert hybrid.dense.client is shared
    assert hybrid.sparse.client is shared


@pytest.mark.anyio
async def test_hybrid_disabled_store_not_marked_degraded(monkeypatch: Any) -> None:
    """An intentionally disabled/unconfigured store must not mark hybrid degraded."""
    monkeypatch.setattr(
        "app.retrieval.hybrid.get_settings",
        lambda: type(
            "S",
            (),
            {
                "RRF_K": 60,
                "HYBRID_PREFETCH_MULTIPLIER": 5,
                "RERANK_TIMEOUT_SECONDS": 5.0,
                "RERANK_ENABLED": False,
                "RERANK_MAX_CANDIDATES": 10,
                "RERANK_MAX_LENGTH": 256,
                "RERANK_ADAPTIVE_ENABLED": True,
                "RERANK_ADAPTIVE_CANDIDATES": 6,
            },
        )(),
    )
    payload = {
        "chunk_id": "c1",
        "doc_id": "d1",
        "text": "hello",
        "provenance": "p",
        "acl_scope": ACLScope.public().model_dump(mode="json"),
    }
    dense = _SlowRetriever(0.0, [("c1", 0.9, payload)])
    sparse = _SlowRetriever(0.0, [])
    sparse.enabled = False
    sparse.last_search_degraded = True  # should be ignored because disabled

    async def _sparse_search(*args: Any, **kwargs: Any):
        return []

    sparse.search = _sparse_search  # type: ignore[assignment]
    hybrid = HybridRetriever(dense_retriever=dense, bm25_retriever=sparse, reranker=object())
    hybrid.rrf_k = 60
    hybrid.prefetch_multiplier = 5

    results = await hybrid.search("q", top_k=1, rerank=False)
    assert len(results) == 1
    assert hybrid.last_search_degraded is False
