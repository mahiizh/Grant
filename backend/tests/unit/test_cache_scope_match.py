from datetime import UTC, datetime

import pytest

from app.core.acl import ACLScope
from app.domain import Chunk, Evidence, Provenance
from app.orchestration.answer_scope import cacheable_for_scope
from tests.fakes.hermetic import build_hermetic_orchestrator

QUERY = "latency ownership"


def _chunk(
    chunk_id: str,
    doc_id: str,
    text: str,
    *,
    owner_user_id: str | None = None,
) -> Chunk:
    return Chunk(
        chunk_id=chunk_id,
        doc_id=doc_id,
        index=0,
        text=text,
        owner_user_id=owner_user_id,
        acl_scope=ACLScope.owner(owner_user_id) if owner_user_id else ACLScope.public(),
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
        provenance=Provenance.from_document(f"user_docs/{doc_id}.md"),
    )


def _evidence(chunk_id: str, scope: ACLScope) -> Evidence:
    return Evidence(
        chunk_id=chunk_id,
        doc_id="doc_1",
        text="reference text",
        score=1.0,
        retrieval_method="hybrid",
        provenance=Provenance.from_document("user_docs/doc_1.md"),
        acl_scope=scope,
    )


def test_cacheable_for_scope_requires_evidence_visible_to_every_viewer() -> None:
    assert cacheable_for_scope(
        thread_scope=ACLScope.public(),
        evidence=[_evidence("public", ACLScope.public())],
        owner_user_id=None,
    )
    assert not cacheable_for_scope(
        thread_scope=ACLScope.public(),
        evidence=[_evidence("private", ACLScope.owner("alice"))],
        owner_user_id="alice",
    )


@pytest.mark.anyio
async def test_public_only_answer_is_cached_and_replayed() -> None:
    orchestrator, _ = build_hermetic_orchestrator(
        [_chunk("chk_public", "doc_public", "latency ownership is documented publicly")]
    )

    first = await orchestrator.run(query=QUERY, acl_scope=ACLScope.public())
    second = await orchestrator.run(query=QUERY, acl_scope=ACLScope.public())

    assert not first["is_cached"]
    assert second["is_cached"]
    assert orchestrator.exact_cache.stats["entries"] == 1


@pytest.mark.anyio
async def test_narrowed_answer_scope_is_not_cached_for_query_scope() -> None:
    orchestrator, _ = build_hermetic_orchestrator(
        [
            _chunk("chk_public", "doc_public", "latency ownership is documented publicly"),
            _chunk(
                "chk_alice",
                "doc_alice_private",
                "latency ownership belongs to alice",
                owner_user_id="alice",
            ),
        ]
    )

    first = await orchestrator.run(
        query=QUERY,
        acl_scope=ACLScope.public(),
        owner_user_id="alice",
    )
    second = await orchestrator.run(
        query=QUERY,
        acl_scope=ACLScope.public(),
        owner_user_id="alice",
    )

    assert not first["is_cached"]
    # A narrowed answer cannot be replayed to the public query scope.
    assert not second["is_cached"]
    assert orchestrator.exact_cache.stats["entries"] == 0
