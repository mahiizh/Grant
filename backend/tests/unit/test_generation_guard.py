"""Audit #9: generated answers must be evidence-backed before they are returned."""

from typing import Any, cast

import pytest

from app.core.acl import ACLScope
from app.domain import Answer, Evidence, Provenance
from app.llm.citations import verify_claim_citations
from app.llm.gateway import ModelResponse
from app.orchestration.workflow import (
    ABSTENTION_ANSWER,
    RAGOrchestrator,
)
from tests.fakes.fake_gateway import FakeModelGateway
from tests.fakes.fake_web import FakeWebClient, FakeWebIngestor
from tests.fakes.in_memory_retrievers import (
    FakeGraphRetriever as GraphRetriever,
)
from tests.fakes.in_memory_retrievers import (
    FakeHybridRetriever as HybridRetriever,
)
from tests.unit.test_orchestration import build_test_orchestrator
from app.graph.retrievers import GraphRetriever as RealGraphRetriever
from app.retrieval.hybrid import HybridRetriever as RealHybridRetriever
from app.web_grounding.web import WebPage

GUARD_SPAN = "Generation Guard: rejected unsupported answer"
CACHE_GUARD_SPAN = "Exact Cache: rejected invalid cached answer"


class FixedGateway(FakeModelGateway):
    """Return fixed grounded/web responses while still counting model calls."""

    def __init__(self, grounded_response: str, web_response: str) -> None:
        super().__init__()
        self.grounded_response = grounded_response
        self.web_response = web_response

    async def complete(self, prompt: str, *args: Any, **kwargs: Any) -> ModelResponse:
        if "Fetched web sources:" in prompt:
            content = self.web_response
        elif "<source_chunk" in prompt:
            content = self.grounded_response
        else:
            content = kwargs.get("mock_response") or self._synthesize(prompt)
        kwargs["mock_response"] = content
        return await super().complete(prompt, *args, **kwargs)


class EmptyHybridRetriever:
    """Retriever with no document evidence, forcing the web branch."""

    async def search(
        self,
        query: str,
        top_k: int = 5,
        filter_criteria: Any = None,
        rerank: bool = True,
        extra_candidates: Any = None,
    ) -> list[Evidence]:
        return []

    async def search_dense(
        self, query: str, top_k: int = 5, filter_criteria: Any = None
    ) -> list[Evidence]:
        return []

    async def search_sparse(
        self, query: str, top_k: int = 5, filter_criteria: Any = None
    ) -> list[Evidence]:
        return []


class EmptyGraphRetriever:
    """Graph retriever that cannot seed any evidence."""

    async def search_entities(
        self, query: str, top_k: int = 5, filter_criteria: Any = None
    ) -> list[dict[str, Any]]:
        return []

    async def find_path(
        self, source: str, target: str, filter_criteria: Any = None
    ) -> list[str] | None:
        return None

    async def retrieve_path_evidence(
        self, path: list[str] | None, filter_criteria: Any = None
    ) -> list[Evidence]:
        return []


class SingleEvidenceHybridRetriever(EmptyHybridRetriever):
    """Retriever with one valid document chunk, so document generation runs."""

    def __init__(self) -> None:
        self.evidence = [
            Evidence(
                chunk_id="chunk_guard_doc_1",
                doc_id="doc_guard_1",
                text="The document contains the supported incident timeline.",
                score=0.9,
                retrieval_method="hybrid",
                provenance=Provenance.from_document("corpus/guard.md"),
                acl_scope=ACLScope.public(),
            )
        ]

    async def search(
        self,
        query: str,
        top_k: int = 5,
        filter_criteria: Any = None,
        rerank: bool = True,
        extra_candidates: Any = None,
    ) -> list[Evidence]:
        return list(self.evidence)


def build_web_orchestrator(
    gateway: FixedGateway,
    url: str,
    hybrid: Any | None = None,
) -> tuple[RAGOrchestrator, FakeWebClient]:
    client = FakeWebClient(
        pages=[
            WebPage(
                url=url,
                title="Grounding guard page",
                text="The fetched page contains the supported answer.",
                fetched_at="2026-11-29T00:00:00Z",
            )
        ]
    )
    orchestrator = RAGOrchestrator(
        hybrid_retriever=cast(
            RealHybridRetriever, hybrid or EmptyHybridRetriever()
        ),
        graph_retriever=cast(RealGraphRetriever, EmptyGraphRetriever()),
        model_gateway=cast(Any, gateway),
        cache_enabled=False,
        web_client=cast(Any, client),
        web_ingestor=cast(Any, FakeWebIngestor()),
    )
    return orchestrator, client


def _spy_on_cache_writes(
    orchestrator: RAGOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    writes: list[dict[str, Any]] = []
    original_set = orchestrator.exact_cache.set

    def spy_set(*args: Any, **kwargs: Any) -> str:
        writes.append({"args": args, "kwargs": kwargs})
        return original_set(*args, **kwargs)

    monkeypatch.setattr(orchestrator.exact_cache, "set", spy_set)
    return writes


@pytest.mark.anyio
async def test_grounded_answer_with_phantom_citation_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator = build_test_orchestrator()
    orchestrator.exact_cache.clear()
    orchestrator.gateway = cast(
        Any, FixedGateway("Unsupported claim [chunk_phantom_0001].", "unused")
    )
    cache_writes = _spy_on_cache_writes(orchestrator, monkeypatch)

    state = await orchestrator.run(
        query="Which database acts as the single source of truth?",
        answer_policy="grounded_only",
    )

    assert state["answer"] == ABSTENTION_ANSWER
    assert state["is_abstention"] is True
    assert state["citations_valid"] is False
    assert state["evidence"] == []
    assert "chunk_phantom_0001" not in state["answer"]
    assert any(span["name"] == GUARD_SPAN for span in state.get("spans", []))
    assert cache_writes == []


@pytest.mark.anyio
async def test_grounded_answer_without_citations_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator = build_test_orchestrator()
    orchestrator.exact_cache.clear()
    orchestrator.gateway = cast(
        Any, FixedGateway("This claim has no inline citation at all.", "unused")
    )
    cache_writes = _spy_on_cache_writes(orchestrator, monkeypatch)

    state = await orchestrator.run(
        query="Which database acts as the single source of truth?",
        answer_policy="grounded_only",
    )

    assert state["is_abstention"] is True
    assert state["citations_valid"] is False
    assert any(span["name"] == GUARD_SPAN for span in state.get("spans", []))
    assert cache_writes == []


@pytest.mark.anyio
async def test_rejected_grounded_answer_makes_one_bounded_web_fallback() -> None:
    url = "https://example.com/guard-fallback"
    gateway = FixedGateway(
        "Unsupported claim [chunk_phantom_0002].",
        f"Fetched page supports the answer [{url}].",
    )
    orchestrator, client = build_web_orchestrator(
        gateway, url, hybrid=SingleEvidenceHybridRetriever()
    )

    state = await orchestrator.run(
        query="What happened in the unusual incident timeline?",
        answer_policy="grounded_plus_web",
    )

    assert state["source_kind"] == "web"
    assert not state["is_abstention"]
    assert state["citations_valid"] is True
    assert url in state["answer"]
    assert "chunk_phantom_0002" not in state["answer"]
    assert len(client.gather_calls) == 1
    assert state["retry_count"] <= 2


@pytest.mark.anyio
async def test_rejected_web_answer_abstains_without_retrying() -> None:
    url = "https://example.com/guard-web"
    gateway = FixedGateway(
        "unused",
        "Unsupported web claim [https://example.com/never-fetched].",
    )
    orchestrator, client = build_web_orchestrator(gateway, url)

    state = await orchestrator.run(
        query="What happened in the unusual incident timeline?",
        answer_policy="grounded_plus_web",
        force_web=True,
    )

    assert state["answer"] == ABSTENTION_ANSWER
    assert state["is_abstention"] is True
    assert state["citations_valid"] is False
    assert "never-fetched" not in state["answer"]
    assert any(span["name"] == GUARD_SPAN for span in state.get("spans", []))
    assert len(client.gather_calls) == 1


@pytest.mark.anyio
async def test_valid_grounded_answer_is_still_returned_and_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator = build_test_orchestrator()
    orchestrator.exact_cache.clear()
    cache_writes = _spy_on_cache_writes(orchestrator, monkeypatch)

    state = await orchestrator.run(
        query="Which database acts as the single source of truth?",
        answer_policy="grounded_only",
    )

    assert not state["is_abstention"]
    assert state["citations_valid"] is True
    assert "[chunk_storage_01]" in state["answer"]
    assert len(cache_writes) == 1
    assert not any(span["name"] == GUARD_SPAN for span in state.get("spans", []))


@pytest.mark.anyio
async def test_invalid_cached_answer_is_not_served() -> None:
    orchestrator = build_test_orchestrator()
    orchestrator.exact_cache.clear()
    query = "Cached generation guard query"
    evidence = Evidence(
        chunk_id="chunk_storage_01",
        doc_id="doc_rfc_001",
        text="Cached answer text",
        score=1.0,
        retrieval_method="hybrid",
        provenance=Provenance.from_document("corpus/rfc_001.md"),
        acl_scope=ACLScope.public(),
    )
    cached_answer = Answer(
        query=query,
        answer="Cached unsupported claim [chunk_phantom_cached].",
        evidence=[evidence],
    )
    orchestrator.exact_cache.set(query, cached_answer, ACLScope.public())

    state = await orchestrator.run(query=query, answer_policy="grounded_only")

    assert state["is_cached"] is False
    assert "chunk_phantom_cached" not in state["answer"]
    assert state["citations_valid"] is True
    assert any(span["name"] == CACHE_GUARD_SPAN for span in state.get("spans", []))


def test_web_chunk_ids_with_url_are_valid_citations() -> None:
    chunk_id = "web_0_https://example.com/page"
    evidence = [
        Evidence(
            chunk_id=chunk_id,
            doc_id="web:https://example.com/page",
            text="Supported web text.",
            score=1.0,
            retrieval_method="web",
            provenance=Provenance.from_agent("https://example.com/page"),
        )
    ]

    result = verify_claim_citations(
        answer_text=f"Supported claim [{chunk_id}].",
        evidence_list=evidence,
    )

    assert result.is_valid is True, result.reason
