"""ACL hardening fixture (Audit items #1, #2, #3, #4, #10).

Tests for items that are not fixed yet are marked ``xfail(strict=True)`` so CI
stays green; remove the marker in the commit that fixes the item. Every test
also runs positive controls, so a "fix" that hides all data fails once its
marker is removed. The fixture uses the isolated live test stores and never
touches developer data.

Actors and scopes:
  A = Alice (private owner), B = Bob (private owner), G = shared-operations.
  Public corpus documents carry no owner/shared scope.
"""

from collections.abc import AsyncGenerator, Sequence
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from neo4j import AsyncGraphDatabase
from sqlalchemy import select

from app.api.routes.query import get_orchestrator, set_orchestrator
from app.core.acl import ACLScope
from app.core.auth import AuthenticatedUser
from app.core.config import get_settings
from app.db.models import DocumentRecord, EntityMentionRecord
from app.db.postgres import DocumentRepository, get_session, init_db
from app.domain import Evidence
from app.domain.ids import generate_doc_id
from app.graph.retrievers import GraphRetriever
from app.indexing.neo4j_indexer import Neo4jIndexer
from app.indexing.outbox_worker import OutboxWorker
from app.ingestion.pipeline import IngestionPipeline
from app.main import app
from app.orchestration.workflow import RAGOrchestrator
from app.retrieval.dense import DenseRetriever
from app.retrieval.filters import RetrievalFilter
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.sparse import BM25Retriever
from tests.fakes.fake_gateway import FakeModelGateway

OWNER_A = "usr_alice_01"
OWNER_B = "usr_bob_02"
GROUP_G = "shared-operations"

PRIVATE_A_SOURCE = "acl_matrix_private_a"
PRIVATE_B_SOURCE = "acl_matrix_private_b"
SHARED_SOURCE = "acl_matrix_shared_g"
PUBLIC_PG_SOURCE = "acl_matrix_public_postgres"
PUBLIC_QDRANT_SOURCE = "acl_matrix_public_qdrant"
PUBLIC_SHARED_NAME_SOURCE = "acl_matrix_public_paymentgateway"

PRIVATE_A_DOC_ID = generate_doc_id(PRIVATE_A_SOURCE)
PRIVATE_B_DOC_ID = generate_doc_id(PRIVATE_B_SOURCE)
SHARED_DOC_ID = generate_doc_id(SHARED_SOURCE)
PUBLIC_PG_DOC_ID = generate_doc_id(PUBLIC_PG_SOURCE)
PUBLIC_QDRANT_DOC_ID = generate_doc_id(PUBLIC_QDRANT_SOURCE)
PUBLIC_SHARED_NAME_DOC_ID = generate_doc_id(PUBLIC_SHARED_NAME_SOURCE)
ALL_DOC_IDS = [
    PRIVATE_A_DOC_ID,
    PRIVATE_B_DOC_ID,
    SHARED_DOC_ID,
    PUBLIC_PG_DOC_ID,
    PUBLIC_QDRANT_DOC_ID,
    PUBLIC_SHARED_NAME_DOC_ID,
]

# The same entity name appears in Alice's private doc, Bob's private doc, the
# shared doc, and a public doc. Only the public occurrence may be used by B.
SHARED_ENTITY_SURFACE = "PaymentGateway"
PG_ENTITY_SURFACE = "PostgreSQL"
QDRANT_ENTITY_SURFACE = "Qdrant"
PRIVATE_ONLY_ALIAS = "Secret Internal Payments Alias"

PRIVATE_A_CONTENT = f"""# Alice Private Ledger
**Document ID**: `{PRIVATE_A_DOC_ID}`

PaymentGateway is gated by CoreBanking. Alice Chen owns this private ledger.
{PRIVATE_ONLY_ALIAS} is an internal codename used only in this private document.
"""

PRIVATE_B_CONTENT = f"""# Bob Private Ledger
**Document ID**: `{PRIVATE_B_DOC_ID}`

PaymentGateway ledger notes for Bob Kumar. Redis mirrors the private ledger.
"""

SHARED_CONTENT = f"""# Shared Operations Runbook
**Document ID**: `{SHARED_DOC_ID}`

PaymentGateway runbook for the operations group. Redis and Outbox are covered here.
"""

PUBLIC_PG_CONTENT = f"""# Public PostgreSQL Note
**Document ID**: `{PUBLIC_PG_DOC_ID}`

PostgreSQL is documented in the public corpus. PUBLIC_MATRIX_SENTINEL is 7.
"""

PUBLIC_QDRANT_CONTENT = f"""# Public Qdrant Note
**Document ID**: `{PUBLIC_QDRANT_DOC_ID}`

Qdrant is documented in the public corpus.
"""

PUBLIC_SHARED_NAME_CONTENT = f"""# Public Payments Note
**Document ID**: `{PUBLIC_SHARED_NAME_DOC_ID}`

PaymentGateway is a public payment service. Redis is used for caching.
"""

ANSWER_QUERY = "PaymentGateway ledger runbook"
PUBLIC_SENTINEL = "PUBLIC_MATRIX_SENTINEL is 7"
PUBLIC_ANSWER_QUERY = "PUBLIC_MATRIX_SENTINEL"
POSITIVE_SEARCH_QUERY = (
    "PaymentGateway PostgreSQL Qdrant Redis Outbox Alice Bob operations public corpus"
)


class _ConstantReranker:
    """Keep these tests about ACL plumbing, not model ranking."""

    def predict_pairs(self, pairs: list[tuple[str, str]]) -> list[float]:
        return [1.0 for _ in pairs]

    def rerank_evidence(
        self,
        query: str,
        candidates: Sequence[Evidence],
        top_k: int | None = None,
    ) -> list[Evidence]:
        scored = [item.model_copy(update={"score": 1.0}) for item in candidates]
        return scored[:top_k] if top_k is not None else scored


def _filter(username: str, scope: str | None = None) -> RetrievalFilter:
    user = AuthenticatedUser(username, get_settings().DEV_USERS[username])
    return user.to_retrieval_filter(scope)


async def _dense_doc_ids(query: str, filter_criteria: RetrievalFilter) -> set[str]:
    dense = DenseRetriever()
    try:
        hits = await dense.search(query, top_k=45, filter_criteria=filter_criteria)
    finally:
        await dense.client.close()
    return {payload["doc_id"] for _, _, payload in hits}


async def _visible_entity_names(username: str, scope: str | None = None) -> set[str]:
    params: dict[str, Any] = {}
    if scope:
        params["scope"] = scope
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            "/api/v1/graph/groups",
            params=params,
            headers={"X-Dev-User": username},
        )
        assert resp.status_code == 200
        names: set[str] = set()
        for group in resp.json()["groups"]:
            detail = await client.get(
                f"/api/v1/graph/groups/{group['group_id']}",
                params={**params, "limit": 500},
                headers={"X-Dev-User": username},
            )
            assert detail.status_code == 200
            for node in detail.json()["nodes"]:
                names.add(str(node["name"]))
    return names


async def _public_answer_control() -> dict[str, Any]:
    """A public caller must still get a grounded answer from visible evidence."""
    orchestrator = RAGOrchestrator(
        hybrid_retriever=HybridRetriever(
            dense_retriever=DenseRetriever(),
            bm25_retriever=BM25Retriever(),
            reranker=_ConstantReranker(),
        ),
        model_gateway=FakeModelGateway(),
        cache_enabled=False,
    )
    state = await orchestrator.run(
        query=PUBLIC_ANSWER_QUERY,
        acl_scope=ACLScope.public(),
        owner_user_id=None,
        is_admin=False,
        answer_policy="grounded_only",
        record_history=False,
    )
    return {
        "answer": str(state.get("answer") or ""),
        "doc_ids": {ev.doc_id for ev in state.get("evidence", [])},
    }


def _assert_positive_controls(controls: dict[str, Any]) -> None:
    """Fail if a fix hides data instead of narrowing only denied data."""
    assert {
        PRIVATE_B_DOC_ID,
        PUBLIC_PG_DOC_ID,
        PUBLIC_QDRANT_DOC_ID,
        PUBLIC_SHARED_NAME_DOC_ID,
    } <= controls["bob_owner_docs"], "positive control: Bob lost his own/public data"
    assert SHARED_DOC_ID in controls["bob_shared_docs"], (
        "positive control: Bob lost data from his shared scope"
    )
    assert PRIVATE_A_DOC_ID not in controls["bob_shared_docs"], (
        "ACL leak in positive control: Bob saw Alice's private doc"
    )
    assert {
        PRIVATE_A_DOC_ID,
        PUBLIC_PG_DOC_ID,
        PUBLIC_QDRANT_DOC_ID,
        PUBLIC_SHARED_NAME_DOC_ID,
    } <= controls["alice_docs"], "positive control: Alice lost her own/public data"
    assert {
        SHARED_ENTITY_SURFACE,
        PG_ENTITY_SURFACE,
        QDRANT_ENTITY_SURFACE,
    } <= controls["bob_entities"], "positive control: expected entities are not visible to Bob"
    assert PUBLIC_SENTINEL in controls["public_answer"], (
        "positive control: public answer no longer contains the expected answer"
    )
    assert PUBLIC_PG_DOC_ID in controls["public_answer_docs"], (
        "positive control: public answer lost its cited public evidence"
    )


@pytest_asyncio.fixture(scope="module")
async def acl_positive_controls(acl_matrix: Any) -> dict[str, Any]:
    """Shared allowed-viewer controls for every ACL test in this module."""
    public_answer = await _public_answer_control()
    controls = {
        "bob_owner_docs": await _dense_doc_ids(POSITIVE_SEARCH_QUERY, _filter("bob")),
        "bob_shared_docs": await _dense_doc_ids(POSITIVE_SEARCH_QUERY, _filter("bob", GROUP_G)),
        "alice_docs": await _dense_doc_ids(POSITIVE_SEARCH_QUERY, _filter("alice")),
        "bob_entities": await _visible_entity_names("bob", GROUP_G),
        "public_answer": public_answer["answer"],
        "public_answer_docs": public_answer["doc_ids"],
    }
    _assert_positive_controls(controls)
    return controls


async def _drain_outbox() -> int:
    worker = OutboxWorker()
    try:
        return await worker.drain()
    finally:
        await worker.qdrant.close()
        await worker.neo4j.close()
        await worker.entity_indexer.close()


async def _delete_docs(doc_ids: list[str]) -> None:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(DocumentRecord).where(DocumentRecord.doc_id.in_(doc_ids))
                )
            )
            .scalars()
            .all()
        )
        for doc in rows:
            await DocumentRepository.delete_document(session, doc.doc_id)
        await session.commit()
    await _drain_outbox()


async def _entity_ids_for(doc_id: str, surface: str) -> set[str]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(EntityMentionRecord.entity_id).where(
                        EntityMentionRecord.doc_id == doc_id,
                        EntityMentionRecord.surface_form == surface,
                    )
                )
            )
            .scalars()
            .all()
        )
    return {str(row) for row in rows}


async def _delete_private_test_edge() -> None:
    settings = get_settings()
    driver = AsyncGraphDatabase.driver(
        settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD)
    )
    try:
        async with driver.session(database=settings.NEO4J_DATABASE) as session:
            await session.run(
                "MATCH ()-[r {doc_id: $doc_id}]->() DELETE r",
                doc_id=PRIVATE_A_DOC_ID,
            )
    finally:
        await driver.close()


@pytest_asyncio.fixture(scope="module")
async def acl_matrix() -> AsyncGenerator[dict[str, Any], None]:
    """Seed private/shared/public docs plus a cross-scope entity collision."""
    await init_db()
    await _delete_docs(ALL_DOC_IDS)
    await _delete_private_test_edge()

    seeds = [
        (PRIVATE_A_CONTENT, PRIVATE_A_SOURCE, ACLScope.owner(OWNER_A), OWNER_A),
        (PRIVATE_B_CONTENT, PRIVATE_B_SOURCE, ACLScope.owner(OWNER_B), OWNER_B),
        (SHARED_CONTENT, SHARED_SOURCE, ACLScope.shared(GROUP_G), OWNER_B),
        (PUBLIC_PG_CONTENT, PUBLIC_PG_SOURCE, ACLScope.public(), None),
        (PUBLIC_QDRANT_CONTENT, PUBLIC_QDRANT_SOURCE, ACLScope.public(), None),
        (
            PUBLIC_SHARED_NAME_CONTENT,
            PUBLIC_SHARED_NAME_SOURCE,
            ACLScope.public(),
            None,
        ),
    ]
    async with get_session() as session:
        for content, source, scope, owner in seeds:
            await IngestionPipeline.ingest_text(
                session=session,
                content=content,
                source_uri=source,
                acl_scope=scope,
                owner_user_id=owner,
                use_gliner=False,
            )
    await _drain_outbox()

    yield {
        "private_a": PRIVATE_A_DOC_ID,
        "private_b": PRIVATE_B_DOC_ID,
        "shared": SHARED_DOC_ID,
        "public_pg": PUBLIC_PG_DOC_ID,
        "public_qdrant": PUBLIC_QDRANT_DOC_ID,
        "public_shared_name": PUBLIC_SHARED_NAME_DOC_ID,
    }

    await _delete_private_test_edge()
    await _delete_docs(ALL_DOC_IDS)


async def _add_private_edge_between_public_entities() -> None:
    """Connect two public entities with an edge only Alice may traverse."""
    pg_ids = await _entity_ids_for(PUBLIC_PG_DOC_ID, PG_ENTITY_SURFACE)
    qdrant_ids = await _entity_ids_for(PUBLIC_QDRANT_DOC_ID, QDRANT_ENTITY_SURFACE)
    assert len(pg_ids) == 1 and len(qdrant_ids) == 1
    neo = Neo4jIndexer()
    try:
        await neo.merge_edge(
            source_id=next(iter(pg_ids)),
            target_id=next(iter(qdrant_ids)),
            relation_type="CO_OCCURS",
            acl_scope=ACLScope.owner(OWNER_A).model_dump(mode="json"),
            properties={"doc_id": PRIVATE_A_DOC_ID},
        )
    finally:
        await neo.close()


async def _visible_degree(entity_id: str) -> int:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/api/v1/graph/neighbors/{entity_id}",
            headers={"X-Dev-User": "bob"},
        )
    assert resp.status_code == 200
    return int(resp.json()["total_neighbors"])


# --- #1: ACL at every hop -------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_private_relationship_must_not_expand_public_path_evidence(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """A denied edge must not let B reach a public neighbour's evidence."""
    _assert_positive_controls(acl_positive_controls)
    await _delete_private_test_edge()
    await _add_private_edge_between_public_entities()
    pg_ids = await _entity_ids_for(PUBLIC_PG_DOC_ID, PG_ENTITY_SURFACE)

    graph = GraphRetriever()
    try:
        evidence = await graph.retrieve_path_evidence(list(pg_ids), filter_criteria=_filter("bob"))
    finally:
        await graph.close()
        await _delete_private_test_edge()

    assert PUBLIC_PG_DOC_ID in {item.doc_id for item in evidence}
    assert PUBLIC_QDRANT_DOC_ID not in {item.doc_id for item in evidence}, (
        "ACL leak: private edge expanded a public path to a hidden neighbour"
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_private_relationship_must_not_inflate_visible_degree(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """Unfiltered degree metadata discloses denied graph structure.

    Delete the adversarial edge first: the previous test must not determine
    this test's baseline (``MERGE`` would otherwise make before == after).
    """
    _assert_positive_controls(acl_positive_controls)
    await _delete_private_test_edge()
    pg_ids = await _entity_ids_for(PUBLIC_PG_DOC_ID, PG_ENTITY_SURFACE)
    assert len(pg_ids) == 1
    pg_id = next(iter(pg_ids))
    before = await _visible_degree(pg_id)
    await _add_private_edge_between_public_entities()
    try:
        after = await _visible_degree(pg_id)
    finally:
        await _delete_private_test_edge()
    assert after == before, "ACL leak: /graph degree counted an edge Bob cannot traverse"


# --- #2: answer scope from evidence ---------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_mixed_scope_answer_must_be_owner_only(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """Private + shared evidence must produce an owner-only Answer node."""
    _assert_positive_controls(acl_positive_controls)
    previous = get_orchestrator()
    orchestrator = RAGOrchestrator(
        hybrid_retriever=HybridRetriever(
            dense_retriever=DenseRetriever(),
            bm25_retriever=BM25Retriever(),
            reranker=_ConstantReranker(),
        ),
        model_gateway=FakeModelGateway(),
        cache_enabled=False,
    )
    set_orchestrator(orchestrator)
    try:
        state = await orchestrator.run(
            query=ANSWER_QUERY,
            acl_scope=ACLScope.shared(GROUP_G),
            owner_user_id=OWNER_B,
            answer_policy="grounded_only",
            record_history=True,
        )
    finally:
        set_orchestrator(previous)

    doc_ids = {ev.doc_id for ev in state.get("evidence", [])}
    assert PRIVATE_B_DOC_ID in doc_ids, "test setup: private evidence was not retrieved"
    assert SHARED_DOC_ID in doc_ids, "test setup: shared evidence was not retrieved"

    await _drain_outbox()
    answer_id = state.get("answer_id")
    assert answer_id, "test setup: no Answer id was recorded"
    settings = get_settings()
    driver = AsyncGraphDatabase.driver(
        settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD)
    )
    try:
        async with driver.session(database=settings.NEO4J_DATABASE) as session:
            row = await (
                await session.run(
                    "MATCH (a:Answer {answer_id: $id}) RETURN a AS answer",
                    id=answer_id,
                )
            ).single()
    finally:
        await driver.close()

    assert row is not None
    answer = row["answer"]
    assert answer.get("owner_user_id") == OWNER_B
    assert not answer.get("shared_scope"), "ACL leak: mixed-scope answer inherited shared scope"
    assert answer.get("is_public") is False


# --- #3: ACL mutation and post-unshare propagation ------------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_document_unshare_revokes_qdrant_and_neo4j_visibility(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """Sharing then unsharing must propagate to both stores and the cache."""
    _assert_positive_controls(acl_positive_controls)
    doc_id = PRIVATE_A_DOC_ID
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        share = await client.patch(
            f"/api/v1/documents/{doc_id}/acl",
            json={"owner_user_id": None, "shared_scope": GROUP_G},
            headers={"X-Dev-User": "alice"},
        )
        assert share.status_code == 200, f"ACL mutation endpoint missing: {share.status_code}"

        bob_shared = _filter("bob", GROUP_G)
        from app.retrieval.dense import DenseRetriever as _DenseRetriever

        shared_hits = {
            payload["doc_id"]
            for _, _, payload in await _DenseRetriever().search(
                "PaymentGateway ledger", top_k=45, filter_criteria=bob_shared
            )
        }
        assert doc_id in shared_hits, "share was not propagated to Qdrant"

        unshare = await client.patch(
            f"/api/v1/documents/{doc_id}/acl",
            json={"owner_user_id": OWNER_A, "shared_scope": None},
            headers={"X-Dev-User": "alice"},
        )
        assert unshare.status_code == 200

        bob_after = {
            payload["doc_id"]
            for _, _, payload in await _DenseRetriever().search(
                "PaymentGateway ledger", top_k=45, filter_criteria=bob_shared
            )
        }
        assert doc_id not in bob_after, "ACL leak: unshare did not revoke Qdrant visibility"

    settings = get_settings()
    driver = AsyncGraphDatabase.driver(
        settings.NEO4J_URI, auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD)
    )
    try:
        async with driver.session(database=settings.NEO4J_DATABASE) as session:
            row = await (
                await session.run(
                    "MATCH (d:Document {doc_id: $id}) "
                    "RETURN d.shared_scope AS shared, d.owner_user_id AS owner",
                    id=doc_id,
                )
            ).single()
    finally:
        await driver.close()
    assert row is not None
    assert row["shared"] in (None, "")
    assert row["owner"] == OWNER_A


# --- #4: shared entity metadata must not mix scopes -----------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_public_entity_must_not_expose_private_alias(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """An alias contributed by a private mention must not surface publicly."""
    _assert_positive_controls(acl_positive_controls)
    public_ids = await _entity_ids_for(PUBLIC_SHARED_NAME_DOC_ID, SHARED_ENTITY_SURFACE)
    assert len(public_ids) == 1
    entity_id = next(iter(public_ids))

    neo = Neo4jIndexer()
    try:
        await neo.merge_node(
            entity_id=entity_id,
            name=SHARED_ENTITY_SURFACE,
            entity_type="SERVICE",
            acl_scope=ACLScope.owner(OWNER_A).model_dump(mode="json"),
            properties={
                "doc_id": PRIVATE_A_DOC_ID,
                "aliases": [PRIVATE_ONLY_ALIAS],
                "source_kind": "document",
            },
        )
    finally:
        await neo.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/api/v1/graph/neighbors/{entity_id}",
            headers={"X-Dev-User": "bob"},
        )
    assert resp.status_code == 200
    aliases = {alias for node in resp.json()["nodes"] for alias in (node.get("aliases") or [])}
    assert PRIVATE_ONLY_ALIAS not in aliases, (
        "ACL leak: public entity projection exposed a private-source alias"
    )


# --- #10: cross-scope entity identity and resolution ----------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_same_entity_name_in_private_and_public_docs_gets_distinct_ids(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """Per-scope entity identity is required so scopes cannot be merged."""
    _assert_positive_controls(acl_positive_controls)
    private_ids = await _entity_ids_for(PRIVATE_A_DOC_ID, SHARED_ENTITY_SURFACE)
    public_ids = await _entity_ids_for(PUBLIC_SHARED_NAME_DOC_ID, SHARED_ENTITY_SURFACE)
    assert private_ids and public_ids, "test setup: same entity name missing from a scope"
    assert private_ids.isdisjoint(public_ids), (
        "ACL leak: private and public mentions merged into one canonical entity"
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_entity_seeds_must_fail_closed_for_ownerless_caller(
    acl_matrix: Any, acl_positive_controls: dict[str, Any]
) -> None:
    """A caller without an owner id must never receive owner-private seeds."""
    _assert_positive_controls(acl_positive_controls)
    private_ids = await _entity_ids_for(PRIVATE_A_DOC_ID, SHARED_ENTITY_SURFACE)
    public_ids = await _entity_ids_for(PUBLIC_SHARED_NAME_DOC_ID, SHARED_ENTITY_SURFACE)
    assert private_ids and public_ids

    # Ownerless non-admin filter: today this disables the Qdrant owner filter.
    criteria = RetrievalFilter(acl_scope=ACLScope.owner(OWNER_B), owner_user_id=None)
    graph = GraphRetriever()
    try:
        seeds = await graph.search_entity_seeds(SHARED_ENTITY_SURFACE, filter_criteria=criteria)
    finally:
        await graph.close()

    seed_ids = {str(seed.get("entity_id") or "") for seed in seeds}
    assert seed_ids.isdisjoint(private_ids), (
        "ACL leak: entity seed search returned a private entity to an ownerless caller"
    )
    assert seed_ids.intersection(public_ids), "test setup: public seed was not returned"
