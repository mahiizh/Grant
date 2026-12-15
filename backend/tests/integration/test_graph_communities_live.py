"""Live-store integration tests for the grouped 2D Graph Explorer endpoints."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.cache.invalidation import CacheInvalidator
from app.core.acl import ACLScope
from app.db.models import EntityMentionRecord, EntityRecord
from app.db.postgres import DocumentRepository, get_session
from app.history.service import QueryHistoryService
from app.indexing.outbox_worker import OutboxWorker
from app.ingestion.pipeline import IngestionPipeline
from app.main import app

pytestmark = pytest.mark.integration


async def _drain_outbox() -> int:
    worker = OutboxWorker()
    try:
        return await worker.drain()
    finally:
        await worker.qdrant.close()
        await worker.neo4j.close()
        await worker.entity_indexer.close()


@pytest.mark.asyncio
async def test_live_grouped_graph_endpoints_acl_and_cache() -> None:
    suffix = uuid.uuid4().hex[:8]
    alice_secret = f"AlicePrivateBeacon{suffix}"
    public_token = f"PublicTopologyService{suffix}"

    alice_doc = (
        f"# Alice Private Doc {suffix}\n\n"
        f"{alice_secret} coordinates Neo4j and Data Platform Team for Alice Chen.\n\n"
        f"{alice_secret} writes to Neo4j every minute."
    )
    public_doc = (
        f"# Public Topology Doc {suffix}\n\n"
        f"{public_token} integrates Qdrant and Redis.\n\n"
        f"{public_token} replicates events via Qdrant."
    )

    async with get_session() as session:
        s_alice = await IngestionPipeline.ingest_text(
            session=session,
            content=alice_doc,
            source_uri=f"groups://alice/{suffix}.md",
            owner_user_id="usr_alice_01",
            use_gliner=False,
        )
        s_pub = await IngestionPipeline.ingest_text(
            session=session,
            content=public_doc,
            source_uri=f"groups://public/{suffix}.md",
            acl_scope=ACLScope.public(),
            use_gliner=False,
        )
        await session.commit()
    assert await _drain_outbox() > 0

    async with get_session() as session:
        pub_eid = (
            await session.execute(
                select(EntityMentionRecord.entity_id)
                .join(EntityRecord, EntityRecord.entity_id == EntityMentionRecord.entity_id)
                .where(
                    EntityMentionRecord.doc_id == s_pub.doc_id,
                    EntityRecord.canonical_name == "PostgreSQL",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if pub_eid is None:
            pub_eid = (
                await session.execute(
                    select(EntityMentionRecord.entity_id)
                    .where(EntityMentionRecord.doc_id == s_pub.doc_id)
                    .limit(1)
                )
            ).scalar_one()

        await QueryHistoryService().record(
            session=session,
            raw_query=f"What does {alice_secret} use?",
            rewritten_query=f"What does {alice_secret} use?",
            answer=f"{alice_secret} uses PostgreSQL.",
            evidence=[],
            source_kind="docs",
            web_sources=[],
            answer_policy="grounded_only",
            acl_scope=ACLScope.owner("usr_alice_01"),
            owner_user_id="usr_alice_01",
            thread_id=None,
            source="docs",
            answer_path=["docs"],
            top_score=0.9,
        )
        await session.commit()
    assert await _drain_outbox() > 0

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        alice = {"X-Dev-User": "alice"}
        bob = {"X-Dev-User": "bob"}

        # Cold then cached for Alice
        g1 = await client.get("/api/v1/graph/groups", headers=alice)
        assert g1.status_code == 200
        g1_body = g1.json()
        assert g1_body["total_groups"] >= 1
        assert g1_body["cached"] is False

        g2 = await client.get("/api/v1/graph/groups", headers=alice)
        assert g2.status_code == 200
        assert g2.json()["cached"] is True

        # Bob must never see Alice's private entity in groups or search
        bob_groups = (await client.get("/api/v1/graph/groups", headers=bob)).json()
        bob_group_text = " ".join(g["label"] for g in bob_groups["groups"])
        assert alice_secret not in bob_group_text

        bob_search = (
            await client.get("/api/v1/graph/search", params={"q": alice_secret}, headers=bob)
        ).json()
        assert all(alice_secret not in r["name"] for r in bob_search["results"])

        alice_search = (
            await client.get("/api/v1/graph/search", params={"q": alice_secret}, headers=alice)
        ).json()
        alice_hit = next(
            (r for r in alice_search["results"] if alice_secret in r["name"]),
            None,
        )
        assert alice_hit is not None
        alice_eid = alice_hit["entity_id"]
        alice_gid = alice_hit["group_id"]

        # Alice can expand her group; Bob never gets Alice's private entity via that group_id
        alice_detail = await client.get(f"/api/v1/graph/groups/{alice_gid}", headers=alice)
        assert alice_detail.status_code == 200
        assert any(n["id"] == alice_eid for n in alice_detail.json()["nodes"])

        bob_detail = await client.get(f"/api/v1/graph/groups/{alice_gid}", headers=bob)
        if alice_gid == "grp_unconnected":
            assert bob_detail.status_code in (200, 404)
            if bob_detail.status_code == 200:
                assert all(n["id"] != alice_eid for n in bob_detail.json()["nodes"])
        else:
            assert bob_detail.status_code == 404

        # 1-hop neighbors + entity detail ACL
        nbrs = await client.get(f"/api/v1/graph/neighbors/{alice_eid}", headers=alice)
        assert nbrs.status_code == 200
        assert nbrs.json()["center_entity_id"] == alice_eid

        bob_nbrs = await client.get(f"/api/v1/graph/neighbors/{alice_eid}", headers=bob)
        assert bob_nbrs.status_code == 404

        # Cache invalidates when index_version bumps
        CacheInvalidator().increment_owner_index_version("usr_alice_01")
        g3 = await client.get("/api/v1/graph/groups", headers=alice)
        assert g3.status_code == 200
        assert g3.json()["cached"] is False

        # Cleanup pub_eid check
        chunks_resp = await client.get(f"/api/v1/graph/entities/{pub_eid}/chunks", headers=bob)
        assert chunks_resp.status_code == 200
        assert all(
            alice_secret not in a["answer"] for a in chunks_resp.json().get("related_answers", [])
        )
        assert s_alice.doc_id

    # Clean up synthetic test documents so shared test stores stay drift-free
    async with get_session() as session:
        await DocumentRepository.delete_document(session=session, doc_id=s_alice.doc_id)
        await DocumentRepository.delete_document(session=session, doc_id=s_pub.doc_id)
        await session.commit()
    await _drain_outbox()
