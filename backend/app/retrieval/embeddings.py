"""Embedding facade backed by the process-wide bounded model runtime."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Sequence
from functools import lru_cache
from threading import RLock

from app.core.config import get_settings
from app.observability.stage_timing import record_stage, timed_stage
from app.runtime import SparseVector, get_models, off_loop

QueryEmbedCacheKey = tuple[str, str, str]
_QUERY_EMBED_CACHE: OrderedDict[QueryEmbedCacheKey, list[float] | SparseVector] = OrderedDict()
_QUERY_EMBED_LOCK = RLock()


def clear_query_embedding_cache() -> None:
    """Clear cached query embeddings (used by tests and config reloads)."""
    with _QUERY_EMBED_LOCK:
        _QUERY_EMBED_CACHE.clear()


def _dense_query(text: str) -> list[float]:
    return get_models().embed_query_dense(text)


def _dense_chunks(texts: Sequence[str]) -> list[list[float]]:
    return get_models().embed_chunks_dense(texts)


def _sparse_query(text: str) -> SparseVector:
    return get_models().embed_query_sparse(text)


def _sparse_chunks(texts: Sequence[str]) -> list[SparseVector]:
    return get_models().embed_chunks_sparse(texts)


class EmbeddingService:
    """Manages dense and sparse embeddings via the shared FastEmbed bundle."""

    def __init__(self) -> None:
        settings = get_settings()
        self.dense_model_name = settings.EMBEDDING_MODEL
        self.sparse_model_name = settings.SPARSE_MODEL
        self.dim = settings.EMBEDDING_DIM

    @staticmethod
    def _timeout() -> float:
        return get_settings().MODEL_INFERENCE_TIMEOUT_SECONDS

    @staticmethod
    def _cache_enabled() -> tuple[bool, int]:
        settings = get_settings()
        enabled = bool(getattr(settings, "QUERY_EMBED_CACHE_ENABLED", True))
        size = max(0, int(getattr(settings, "QUERY_EMBED_CACHE_SIZE", 0)))
        return enabled and size > 0, size

    @staticmethod
    def _clone_cached(value: list[float] | SparseVector) -> list[float] | SparseVector:
        if isinstance(value, SparseVector):
            return SparseVector(indices=list(value.indices), values=list(value.values))
        return list(value)

    def _cache_get(self, key: QueryEmbedCacheKey) -> list[float] | SparseVector | None:
        enabled, _ = self._cache_enabled()
        if not enabled:
            return None
        with _QUERY_EMBED_LOCK:
            value = _QUERY_EMBED_CACHE.get(key)
            if value is None:
                return None
            _QUERY_EMBED_CACHE.move_to_end(key)
            return self._clone_cached(value)

    def _cache_set(self, key: QueryEmbedCacheKey, value: list[float] | SparseVector) -> None:
        enabled, size = self._cache_enabled()
        if not enabled:
            return
        clone = self._clone_cached(value)
        with _QUERY_EMBED_LOCK:
            _QUERY_EMBED_CACHE[key] = clone
            _QUERY_EMBED_CACHE.move_to_end(key)
            while len(_QUERY_EMBED_CACHE) > size:
                _QUERY_EMBED_CACHE.popitem(last=False)

    def embed_query_dense(self, query: str) -> list[float]:
        """Generate normalized dense embedding for a single query."""
        key = ("dense", self.dense_model_name, query)
        cached = self._cache_get(key)
        if isinstance(cached, list):
            record_stage("embed", 0.0)
            return cached
        value = _dense_query(query)
        self._cache_set(key, value)
        return list(value)

    async def aembed_query_dense(self, query: str) -> list[float]:
        key = ("dense", self.dense_model_name, query)
        cached = self._cache_get(key)
        if isinstance(cached, list):
            record_stage("embed", 0.0)
            return cached
        async with timed_stage("embed"):
            value = await off_loop(_dense_query, query, timeout=self._timeout())
        self._cache_set(key, value)
        return list(value)

    def embed_chunks_dense(self, texts: Sequence[str]) -> list[list[float]]:
        """Generate normalized dense embeddings for chunks."""
        return _dense_chunks(texts)

    async def aembed_chunks_dense(self, texts: Sequence[str]) -> list[list[float]]:
        return await off_loop(_dense_chunks, texts, timeout=self._timeout())

    def embed_query_sparse(self, query: str) -> SparseVector:
        """Generate sparse BM25 token weights for a single query."""
        key = ("sparse", self.sparse_model_name, query)
        cached = self._cache_get(key)
        if isinstance(cached, SparseVector):
            record_stage("embed", 0.0)
            return cached
        value = _sparse_query(query)
        self._cache_set(key, value)
        return SparseVector(indices=list(value.indices), values=list(value.values))

    async def aembed_query_sparse(self, query: str) -> SparseVector:
        key = ("sparse", self.sparse_model_name, query)
        cached = self._cache_get(key)
        if isinstance(cached, SparseVector):
            record_stage("embed", 0.0)
            return cached
        async with timed_stage("embed"):
            value = await off_loop(_sparse_query, query, timeout=self._timeout())
        self._cache_set(key, value)
        return SparseVector(indices=list(value.indices), values=list(value.values))

    def embed_chunks_sparse(self, texts: Sequence[str]) -> list[SparseVector]:
        """Generate sparse BM25 token weights for multiple texts."""
        return _sparse_chunks(texts)

    async def aembed_chunks_sparse(self, texts: Sequence[str]) -> list[SparseVector]:
        return await off_loop(_sparse_chunks, texts, timeout=self._timeout())

    def embed_query(self, query: str) -> tuple[list[float], SparseVector]:
        """Embed a query into both dense and sparse representations."""
        return self.embed_query_dense(query), self.embed_query_sparse(query)

    async def aembed_query(self, query: str) -> tuple[list[float], SparseVector]:
        dense, sparse = await asyncio.gather(
            self.aembed_query_dense(query),
            self.aembed_query_sparse(query),
        )
        return dense, sparse


@lru_cache(maxsize=1)
def get_embedding_service() -> EmbeddingService:
    """Singleton getter for the embedding facade (model loading stays lazy)."""
    return EmbeddingService()
