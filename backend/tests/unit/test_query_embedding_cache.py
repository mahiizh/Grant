from typing import Any

import pytest

from app.core.config import get_settings
from app.observability.stage_timing import end_stage_timings, start_stage_timings
from app.retrieval.embeddings import (
    EmbeddingService,
    SparseVector,
    clear_query_embedding_cache,
)


class CountingEmbedModels:
    def __init__(self) -> None:
        self.dense_calls: list[str] = []
        self.sparse_calls: list[str] = []

    def embed_query_dense(self, text: str) -> list[float]:
        self.dense_calls.append(text)
        return [float(len(text)), 1.0, 0.0]

    def embed_query_sparse(self, text: str) -> SparseVector:
        self.sparse_calls.append(text)
        return SparseVector(indices=[len(text)], values=[1.0])


@pytest.fixture(autouse=True)
def reset_embedding_cache() -> Any:
    clear_query_embedding_cache()
    yield
    clear_query_embedding_cache()


@pytest.mark.anyio
async def test_query_embedding_cache_reuses_dense_and_sparse(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_SIZE", 64)
    counter = CountingEmbedModels()
    monkeypatch.setattr("app.retrieval.embeddings._dense_query", counter.embed_query_dense)
    monkeypatch.setattr("app.retrieval.embeddings._sparse_query", counter.embed_query_sparse)
    service = EmbeddingService()

    dense1 = await service.aembed_query_dense("What is AtlasCache?")
    dense2 = await service.aembed_query_dense("What is AtlasCache?")
    sparse1 = await service.aembed_query_sparse("What is AtlasCache?")
    sparse2 = await service.aembed_query_sparse("What is AtlasCache?")

    assert dense1 == dense2 == [19.0, 1.0, 0.0]
    assert sparse1 == sparse2 == SparseVector(indices=[19], values=[1.0])
    assert counter.dense_calls == ["What is AtlasCache?"]
    assert counter.sparse_calls == ["What is AtlasCache?"]


@pytest.mark.anyio
async def test_query_embedding_cache_separates_model_and_text(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_SIZE", 64)
    counter = CountingEmbedModels()
    monkeypatch.setattr("app.retrieval.embeddings._dense_query", counter.embed_query_dense)
    monkeypatch.setattr("app.retrieval.embeddings._sparse_query", counter.embed_query_sparse)

    service_a = EmbeddingService()
    service_a.dense_model_name = "model-a"
    service_a.sparse_model_name = "sparse-a"
    service_b = EmbeddingService()
    service_b.dense_model_name = "model-b"
    service_b.sparse_model_name = "sparse-b"

    await service_a.aembed_query_dense("same query")
    await service_b.aembed_query_dense("same query")
    await service_a.aembed_query_dense("different query")
    await service_a.aembed_query_sparse("same query")
    await service_b.aembed_query_sparse("same query")

    assert counter.dense_calls == ["same query", "same query", "different query"]
    assert counter.sparse_calls == ["same query", "same query"]


@pytest.mark.anyio
async def test_query_embedding_cache_is_bounded(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_SIZE", 1)
    counter = CountingEmbedModels()
    monkeypatch.setattr("app.retrieval.embeddings._dense_query", counter.embed_query_dense)
    service = EmbeddingService()

    await service.aembed_query_dense("q1")
    await service.aembed_query_dense("q2")
    await service.aembed_query_dense("q1")

    assert counter.dense_calls == ["q1", "q2", "q1"]


@pytest.mark.anyio
async def test_query_embedding_cache_can_be_disabled(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_ENABLED", False)
    counter = CountingEmbedModels()
    monkeypatch.setattr("app.retrieval.embeddings._dense_query", counter.embed_query_dense)
    service = EmbeddingService()

    await service.aembed_query_dense("same")
    await service.aembed_query_dense("same")

    assert counter.dense_calls == ["same", "same"]


@pytest.mark.anyio
async def test_query_embedding_cache_hit_records_zero_embed_stage(monkeypatch: Any) -> None:
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_ENABLED", True)
    monkeypatch.setattr(get_settings(), "QUERY_EMBED_CACHE_SIZE", 64)
    counter = CountingEmbedModels()
    monkeypatch.setattr("app.retrieval.embeddings._dense_query", counter.embed_query_dense)
    service = EmbeddingService()

    timings, token = start_stage_timings()
    try:
        await service.aembed_query_dense("cache me")
        first = timings.get("embed", 0.0)
        await service.aembed_query_dense("cache me")
        second = timings.get("embed", 0.0)
    finally:
        end_stage_timings(token)

    assert counter.dense_calls == ["cache me"]
    assert first >= 0.0
    assert second == first
