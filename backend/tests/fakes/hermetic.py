from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.core.acl import ACLScope
from app.domain import Chunk, Entity, Evidence, Provenance, Relation
from app.ingestion.chunking import chunk_parsed_document
from app.ingestion.corpus import iter_corpus_files
from app.ingestion.extraction import EntityRelationExtractor
from app.ingestion.parse import parse_markdown
from app.orchestration.workflow import NOT_FOUND_MARKER, RAGOrchestrator
from tests.fakes.fake_gateway import FakeModelGateway
from tests.fakes.in_memory_cache import FakeExactCache
from tests.fakes.in_memory_retrievers import (
    FakeBM25Retriever,
    FakeDenseRetriever,
    FakeGraphRetriever,
    FakeHybridRetriever,
)


def _scope_for(metadata: dict[str, object]) -> ACLScope:
    """Mirror ingestion frontmatter parsing: only owner/shared are meaningful."""
    shared = metadata.get("shared_scope") or metadata.get("acl_scope")
    if shared and str(shared).lower() != "public":
        return ACLScope.shared(str(shared))
    return ACLScope.public()


class FakeQueryHistory:
    """In-memory query/answer recorder for API tests that use a fake orchestrator."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> tuple[str, str]:
        index = len(self.calls) + 1
        query_id = f"qry-fake-{index:04d}"
        answer_id = f"ans-fake-{index:04d}"
        self.calls.append({"query_id": query_id, "answer_id": answer_id, **kwargs})
        return query_id, answer_id


def load_corpus_chunks(corpus_dir: Path | str) -> list[Chunk]:
    """Chunk a caller-supplied corpus directory without touching any demo corpus."""
    root = Path(corpus_dir).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Corpus directory not found at: {root}")

    chunks: list[Chunk] = []
    for path in iter_corpus_files(root):
        parsed = parse_markdown(path.read_text(encoding="utf-8"), source_path=path.as_posix())
        scope = _scope_for(parsed.metadata)
        owner = parsed.metadata.get("owner_user_id")
        owner_user_id = str(owner) if owner else None
        # Mirror the production Qdrant payload: an owner-scoped document carries
        # ACLScope.owner(...), not a public scope with an owner_user_id field.
        if owner_user_id is not None:
            scope = ACLScope.owner(owner_user_id)
        produced = chunk_parsed_document(parsed, path.as_posix(), scope)
        if owner_user_id is not None:
            produced = [c.model_copy(update={"owner_user_id": owner_user_id}) for c in produced]
        chunks.extend(produced)
    return chunks


def build_hermetic_orchestrator(
    chunks: Sequence[Chunk],
) -> tuple[RAGOrchestrator, list[Chunk]]:
    """Build an in-memory orchestrator over the supplied chunks.

    No Redis, Qdrant, Neo4j, PostgreSQL, network, or API key is touched.
    """
    materialized = list(chunks)
    all_entities: dict[str, Entity] = {}
    all_relations: list[Relation] = []

    for chunk in materialized:
        result = EntityRelationExtractor.extract_from_chunk(chunk)
        entities, relations = EntityRelationExtractor.to_domain_graph(result, chunk)
        for entity in entities:
            if entity.entity_id not in all_entities:
                all_entities[entity.entity_id] = entity
            else:
                existing = all_entities[entity.entity_id]
                all_entities[entity.entity_id] = existing.model_copy(
                    update={
                        "acl_scope": existing.acl_scope.union(entity.acl_scope),
                        "source_chunk_ids": list(
                            dict.fromkeys(existing.source_chunk_ids + entity.source_chunk_ids)
                        ),
                    }
                )
        all_relations.extend(relations)

    dense = FakeDenseRetriever(embedding_dim=128)
    sparse = FakeBM25Retriever()
    hybrid = FakeHybridRetriever(dense=dense, sparse=sparse)
    hybrid.index_chunks(materialized)

    graph = FakeGraphRetriever()
    graph.index_graph(list(all_entities.values()), all_relations, materialized)

    orchestrator = RAGOrchestrator(
        hybrid_retriever=hybrid,  # type: ignore[arg-type]
        graph_retriever=graph,  # type: ignore[arg-type]
        exact_cache=FakeExactCache(),  # type: ignore[arg-type]
        model_gateway=FakeModelGateway(),
        query_history=FakeQueryHistory(),  # type: ignore[arg-type]
    )
    return orchestrator, materialized


class EmptyHybridRetriever:
    """Retriever returning no document chunks."""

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
    """Graph retriever with no entities or paths."""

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


class EvidenceHybridRetriever:
    """Retriever returning one local document chunk."""

    def __init__(self) -> None:
        self.chunk = Chunk(
            chunk_id="chunk_docs_1",
            doc_id="doc_docs_1",
            index=0,
            text="PostgreSQL is the authoritative document store.",
            tokens=8,
            acl_scope=ACLScope.public(),
            provenance=Provenance.from_document("corpus/docs.md"),
        )
        self.evidence = [
            Evidence(
                chunk_id=self.chunk.chunk_id,
                doc_id=self.chunk.doc_id,
                text=self.chunk.text,
                score=0.9,
                retrieval_method="hybrid",
                provenance=self.chunk.provenance,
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

    async def search_dense(
        self, query: str, top_k: int = 5, filter_criteria: Any = None
    ) -> list[Evidence]:
        return list(self.evidence)

    async def search_sparse(
        self, query: str, top_k: int = 5, filter_criteria: Any = None
    ) -> list[Evidence]:
        return list(self.evidence)


class FakeHistory:
    """Write-only history recorder; a repeat answer must never come from here."""

    def __init__(self) -> None:
        self.record_calls: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> tuple[str, str]:
        self.record_calls.append(kwargs)
        return f"qry-{len(self.record_calls)}", f"ans-{len(self.record_calls)}"


class NotFoundGateway(FakeModelGateway):
    """Return NOT_FOUND for grounded prompts."""

    async def complete(self, prompt: str, *args: Any, **kwargs: Any) -> Any:
        grounded = "<source_chunk" in prompt
        default_mock = kwargs.pop("mock_response", None)
        return await super().complete(
            prompt,
            *args,
            mock_response=NOT_FOUND_MARKER if grounded else default_mock,
            **kwargs,
        )


def build_orchestrator(
    *,
    hybrid: Any | None = None,
    history: Any = None,
    gateway: Any | None = None,
    record_history: bool = False,
) -> RAGOrchestrator:
    return RAGOrchestrator(
        hybrid_retriever=hybrid or EvidenceHybridRetriever(),  # type: ignore[arg-type]
        graph_retriever=EmptyGraphRetriever(),  # type: ignore[arg-type]
        exact_cache=FakeExactCache(),  # type: ignore[arg-type]
        model_gateway=gateway or FakeModelGateway(),
        cache_enabled=False,
        query_history=history,
        record_history=record_history,
    )
