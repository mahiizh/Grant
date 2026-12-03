from collections import OrderedDict
from collections.abc import Sequence
from functools import lru_cache
from threading import RLock
from typing import Any

from app.core.config import get_settings
from app.domain import Evidence
from app.runtime import RERANK_POOL, get_models, off_loop

ScoreCacheKey = tuple[str, str, str, int]
_RERANK_SCORE_CACHE: OrderedDict[ScoreCacheKey, float] = OrderedDict()
_RERANK_SCORE_LOCK = RLock()


def clear_rerank_score_cache() -> None:
    """Clear cached cross-encoder scores (used by tests and config reloads)."""
    with _RERANK_SCORE_LOCK:
        _RERANK_SCORE_CACHE.clear()


class CrossEncoderReranker:
    """Reranker backed by the process-wide warmed CrossEncoder model."""

    def __init__(self, model_name: str | None = None, model: Any | None = None) -> None:
        settings = get_settings()
        self.model_name = model_name or settings.RERANKER_MODEL
        self._model = model

    @property
    def model(self) -> Any:
        """Return the warmed model owned by :class:`app.runtime.Models`."""
        if self._model is None:
            self._model = get_models().reranker
        return self._model

    def _cache_key(self, query: str, text: str, max_length: int) -> ScoreCacheKey:
        return (str(self.model_name), query, text, int(max_length))

    async def rerank_evidence_async(
        self,
        query: str,
        candidates: Sequence[Evidence],
        top_k: int | None = None,
    ) -> list[Evidence]:
        """Run CrossEncoder inference on the dedicated pool, off the event loop."""
        settings = get_settings()
        timeout = min(settings.MODEL_INFERENCE_TIMEOUT_SECONDS, settings.RERANK_TIMEOUT_SECONDS)
        return await off_loop(
            self.rerank_evidence,
            query,
            list(candidates),
            top_k,
            timeout=timeout,
            pool=RERANK_POOL,
        )

    def predict_pairs(
        self, pairs: Sequence[tuple[str, str]], max_length: int | None = None
    ) -> list[float]:
        """Compute reranking scores for query-passage pairs.

        Repeated pairs (including repeats inside one batch) reuse a bounded,
        process-local score cache. The cache key contains only non-sensitive
        model input; ACL filtering happens before candidates reach this method.
        """
        pair_list = list(pairs)
        if not pair_list:
            return []

        settings = get_settings()
        resolved_max_length = (
            settings.RERANK_MAX_LENGTH if max_length is None else int(max_length)
        )
        cache_enabled = bool(
            getattr(settings, "RERANK_SCORE_CACHE_ENABLED", True)
        )
        cache_size = max(0, int(getattr(settings, "RERANK_SCORE_CACHE_SIZE", 0)))

        if not cache_enabled or cache_size == 0:
            scores = self.model.predict(pair_list, max_length=resolved_max_length)
            return [float(score) for score in scores]

        keys = [
            self._cache_key(query, text, resolved_max_length) for query, text in pair_list
        ]
        scores_by_key: dict[ScoreCacheKey, float] = {}
        missing_pairs: list[tuple[str, str]] = []
        missing_keys: list[ScoreCacheKey] = []
        seen_missing: set[ScoreCacheKey] = set()

        with _RERANK_SCORE_LOCK:
            for key, pair in zip(keys, pair_list, strict=True):
                if key in _RERANK_SCORE_CACHE:
                    scores_by_key[key] = _RERANK_SCORE_CACHE[key]
                    _RERANK_SCORE_CACHE.move_to_end(key)
                elif key not in seen_missing:
                    seen_missing.add(key)
                    missing_keys.append(key)
                    missing_pairs.append(pair)

        if missing_pairs:
            predicted = self.model.predict(missing_pairs, max_length=resolved_max_length)
            with _RERANK_SCORE_LOCK:
                for key, score in zip(missing_keys, predicted, strict=True):
                    value = float(score)
                    scores_by_key[key] = value
                    _RERANK_SCORE_CACHE[key] = value
                    _RERANK_SCORE_CACHE.move_to_end(key)
                while len(_RERANK_SCORE_CACHE) > cache_size:
                    _RERANK_SCORE_CACHE.popitem(last=False)

        return [scores_by_key[key] for key in keys]

    def rerank_evidence(
        self,
        query: str,
        candidates: Sequence[Evidence],
        top_k: int | None = None,
    ) -> list[Evidence]:
        """Score the top candidate head against the query and sort by score."""
        if not candidates:
            return []

        settings = get_settings()
        # Prefetching is wide so dense+sparse recall is high, but cross-encoding
        # every candidate is what caused the 5 s timeout. Only the fused head is
        # worth scoring for Ask latency.
        max_candidates = max(0, int(getattr(settings, "RERANK_MAX_CANDIDATES", 10)))
        adaptive_enabled = bool(getattr(settings, "RERANK_ADAPTIVE_ENABLED", True))
        adaptive_cap = max(0, int(getattr(settings, "RERANK_ADAPTIVE_CANDIDATES", max_candidates)))
        cap = max_candidates
        if adaptive_enabled:
            floor = top_k if top_k is not None else 0
            cap = min(cap, max(floor, adaptive_cap))
        head = list(candidates)[:cap]
        pairs = [(query, ev.text) for ev in head]
        scores = self.predict_pairs(pairs)

        # Preserve the candidate's ACL metadata and lineage. Dropping acl_scope
        # here made answer-scope derivation fail closed and suppressed every
        # exact-cache write on the reranked path.
        reranked = [
            ev.model_copy(
                update={
                    "score": round(score, 5),
                    "retrieval_method": "rerank",
                }
            )
            for ev, score in zip(head, scores, strict=True)
        ]

        reranked.sort(key=lambda x: x.score, reverse=True)
        if top_k is not None:
            return reranked[:top_k]
        return reranked


@lru_cache(maxsize=1)
def get_reranker() -> CrossEncoderReranker:
    """Singleton getter for the CrossEncoder reranker."""
    return CrossEncoderReranker()
