"""Unit tests for ACL-filtered Louvain graph communities, caching, search, neighbors, and caps."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import graph as graph_route
from app.cache.invalidation import CacheInvalidator
from app.core.acl import ACLScope
from app.db.models import (
    AnswerRecord,
    Base,
    ChunkRecord,
    DocumentRecord,
    EntityMentionRecord,
    QueryRecord,
)
from app.db.postgres import get_db_session
from app.graph import communities as comm_module
from app.graph.communities import (
    CommunityCache,
    compute_entity_communities,
    get_or_compute_communities,
)
from app.main import app
from app.retrieval.filters import RetrievalFilter
from tests.fakes.fake_redis import FakeRedis


class _FakeRecord(dict):
    def data(self) -> dict[str, Any]:
        return dict(self)


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = [_FakeRecord(r) for r in rows]

    async def data(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]

    async def single(self) -> _FakeRecord | None:
        return self._rows[0] if self._rows else None


class _FakeNeo4jSession:
    def __init__(
        self,
        entities: list[dict[str, Any]],
        edges: list[dict[str, Any]],
    ) -> None:
        self.entities = entities
        self.edges = edges

    async def __aenter__(self) -> _FakeNeo4jSession:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def _permits(self, item: dict[str, Any], params: dict[str, Any]) -> bool:
        if params.get("acl_is_admin"):
            return True
        owner = str(item.get("owner_user_id") or "")
        shared = str(item.get("shared_scope") or "")
        is_public = bool(item.get("is_public", False))
        allowed_owners = set(params.get("acl_owner_user_ids") or [])
        if params.get("acl_owner_user_id"):
            allowed_owners.add(params["acl_owner_user_id"])
        allowed_shared = set(params.get("acl_shared_scopes") or [])
        if params.get("acl_shared_scope"):
            allowed_shared.add(params["acl_shared_scope"])
        if owner and owner in allowed_owners:
            return True
        if shared and shared in allowed_shared:
            return True
        return is_public and not owner and not shared

    async def run(self, cypher: str, **params: Any) -> _FakeResult:
        if "MATCH (e:Entity)" in cypher and "toLower(e.name) CONTAINS" in cypher:
            q = str(params.get("q", "")).lower()
            rows = [
                {"id": e["id"], "name": e["name"], "type": e["entity_type"]}
                for e in self.entities
                if q in e["name"].lower() and self._permits(e, params)
            ]
            return _FakeResult(rows[: int(params.get("limit", 15))])

        if "MATCH (e:Entity)" in cypher:
            rows = [e for e in self.entities if self._permits(e, params)]
            return _FakeResult(rows)

        if "MATCH (a:Entity {id: $entity_id})-[r]-(b:Entity)" in cypher:
            eid = params["entity_id"]
            by_id = {e["id"]: e for e in self.entities}
            nbr_rows: list[dict[str, Any]] = []
            for edge in self.edges:
                src, tgt = edge["source"], edge["target"]
                if src != eid and tgt != eid:
                    continue
                other_id = tgt if src == eid else src
                center = by_id.get(eid)
                other = by_id.get(other_id)
                if not center or not other:
                    continue
                if not (
                    self._permits(center, params)
                    and self._permits(other, params)
                    and self._permits(edge, params)
                ):
                    continue
                if edge["label"] == "SAME_AS" and not (
                    self._permits(by_id[src], params) and self._permits(by_id[tgt], params)
                ):
                    continue
                nbr_rows.append(
                    {
                        "id": other["id"],
                        "name": other["name"],
                        "entity_type": other["entity_type"],
                        "aliases": other.get("aliases", []),
                        "ingested_at": other.get("ingested_at"),
                        "source_kind": other.get("source_kind"),
                        "source_kinds": other.get("source_kinds", []),
                        "source": src,
                        "target": tgt,
                        "label": edge["label"],
                        "count": edge.get("count"),
                        "rel_ingested_at": edge.get("ingested_at"),
                    }
                )
            return _FakeResult(nbr_rows)

        if "MATCH (a:Entity)-[r]->(b:Entity)" in cypher:
            by_id = {e["id"]: e for e in self.entities}
            rows = []
            for edge in self.edges:
                a = by_id.get(edge["source"])
                b = by_id.get(edge["target"])
                if not a or not b:
                    continue
                if not (
                    self._permits(a, params)
                    and self._permits(b, params)
                    and self._permits(edge, params)
                ):
                    continue
                if edge["label"] == "SAME_AS" and not (
                    self._permits(a, params) and self._permits(b, params)
                ):
                    continue
                rows.append(edge)
            return _FakeResult(rows)

        return _FakeResult([])


class _FakeDriver:
    def __init__(self, entities: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
        self.entities = entities
        self.edges = edges
        self.calls = 0

    def session(self, database: str | None = None) -> _FakeNeo4jSession:
        self.calls += 1
        return _FakeNeo4jSession(self.entities, self.edges)

    async def close(self) -> None:
        return None


def _fixture_graph() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entities = [
        # Cluster 1 (public): Postgres + Outbox + Qdrant
        {"id": "ent_pg", "name": "PostgreSQL", "entity_type": "Database", "is_public": True},
        {"id": "ent_outbox", "name": "OutboxWorker", "entity_type": "Software", "is_public": True},
        {"id": "ent_qdrant", "name": "Qdrant", "entity_type": "Database", "is_public": True},
        # Cluster 2 (public): Payments + Redis
        {"id": "ent_pay", "name": "PaymentGateway", "entity_type": "Software", "is_public": True},
        {"id": "ent_redis", "name": "Redis", "entity_type": "Database", "is_public": True},
        {"id": "ent_core", "name": "CoreBanking", "entity_type": "Software", "is_public": True},
        # Alice private cluster + cross-link to public PostgreSQL
        {
            "id": "ent_alice_secret",
            "name": "AliceSecretVault",
            "entity_type": "Concept",
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        },
        {
            "id": "ent_alice_key",
            "name": "AliceMasterKey",
            "entity_type": "Control",
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        },
    ]
    edges = [
        {
            "source": "ent_pg",
            "target": "ent_outbox",
            "label": "CO_OCCURS",
            "count": 8,
            "is_public": True,
        },
        {
            "source": "ent_pg",
            "target": "ent_qdrant",
            "label": "CO_OCCURS",
            "count": 6,
            "is_public": True,
        },
        {
            "source": "ent_outbox",
            "target": "ent_qdrant",
            "label": "CO_OCCURS",
            "count": 5,
            "is_public": True,
        },
        {
            "source": "ent_pay",
            "target": "ent_redis",
            "label": "CO_OCCURS",
            "count": 9,
            "is_public": True,
        },
        {
            "source": "ent_pay",
            "target": "ent_core",
            "label": "CO_OCCURS",
            "count": 7,
            "is_public": True,
        },
        {
            "source": "ent_redis",
            "target": "ent_core",
            "label": "CO_OCCURS",
            "count": 6,
            "is_public": True,
        },
        # Weak inter-group link between public clusters
        {
            "source": "ent_pg",
            "target": "ent_pay",
            "label": "CO_OCCURS",
            "count": 1,
            "is_public": True,
        },
        # Alice private edges
        {
            "source": "ent_alice_secret",
            "target": "ent_alice_key",
            "label": "CO_OCCURS",
            "count": 10,
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        },
        {
            "source": "ent_alice_secret",
            "target": "ent_pg",
            "label": "CO_OCCURS",
            "count": 4,
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        },
    ]
    return entities, edges


def test_deterministic_louvain_grouping_and_labels() -> None:
    entities, edges = _fixture_graph()
    public_entities = [e for e in entities if e.get("is_public")]
    public_edges = [e for e in edges if e.get("is_public")]

    first = compute_entity_communities(public_entities, public_edges)
    second = compute_entity_communities(
        list(reversed(public_entities)), list(reversed(public_edges))
    )

    assert len(first.groups) == 2
    assert [g.group_id for g in first.groups] == [g.group_id for g in second.groups]
    assert [g.label for g in first.groups] == [g.label for g in second.groups]
    assert len(first.inter_group_edges) == 1
    assert first.inter_group_edges[0].weight == 1

    # Labels are top weighted-degree entities (no LLM)
    all_labels = " | ".join(g.label for g in first.groups)
    assert "PostgreSQL" in all_labels
    assert "PaymentGateway" in all_labels


def test_group_member_truncation_at_cap() -> None:
    entities = [
        {
            "id": f"ent_{i:03d}",
            "name": f"Entity {i:03d}",
            "entity_type": "Concept",
            "is_public": True,
        }
        for i in range(165)
    ]
    edges = [
        {
            "source": "ent_000",
            "target": f"ent_{i:03d}",
            "label": "CO_OCCURS",
            "count": 2,
            "is_public": True,
        }
        for i in range(1, 165)
    ]
    graph = compute_entity_communities(entities, edges)
    assert len(graph.groups) == 1
    gid = graph.groups[0].group_id
    detail = graph.get_group_detail(gid, cap=150)
    assert detail is not None
    _group, members, intra_edges, truncated = detail
    assert truncated is True
    assert len(members) == 150
    assert all(
        edge.source in {m.id for m in members} and edge.target in {m.id for m in members}
        for edge in intra_edges
    )


@pytest.mark.anyio
async def test_community_cache_invalidates_on_index_version_bump() -> None:
    entities, edges = _fixture_graph()
    driver = _FakeDriver(entities, edges)
    fake_redis = FakeRedis()
    cache = CommunityCache(redis_client=fake_redis)  # type: ignore[arg-type]

    alice_filter = RetrievalFilter(
        acl_scope=ACLScope.owner("usr_alice_01"), owner_user_id="usr_alice_01"
    )

    cold = await get_or_compute_communities(alice_filter, cache=cache, driver=driver)  # type: ignore[arg-type]
    assert cold.cached is False
    assert driver.calls == 1  # combined Cypher query

    warm = await get_or_compute_communities(alice_filter, cache=cache, driver=driver)  # type: ignore[arg-type]
    assert warm.cached is True
    assert driver.calls == 1  # served from Redis without hitting Neo4j

    # Bump owner index_version via CacheInvalidator -> must recompute
    inv = CacheInvalidator(redis_client=fake_redis)  # type: ignore[arg-type]
    inv.increment_owner_index_version("usr_alice_01")

    after_bump = await get_or_compute_communities(alice_filter, cache=cache, driver=driver)  # type: ignore[arg-type]
    assert after_bump.cached is False
    assert driver.calls == 2


@pytest.mark.anyio
async def test_grouped_graph_endpoints_acl_and_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    entities, edges = _fixture_graph()
    # Add 30 public neighbors around ent_pg to test neighbor cap=25
    for i in range(30):
        nid = f"ent_pub_n_{i:02d}"
        entities.append(
            {"id": nid, "name": f"Neighbor {i:02d}", "entity_type": "Concept", "is_public": True}
        )
        edges.append(
            {
                "source": "ent_pg",
                "target": nid,
                "label": "CO_OCCURS",
                "count": 30 - i,
                "is_public": True,
            }
        )

    fake_redis = FakeRedis()
    driver = _FakeDriver(entities, edges)

    monkeypatch.setattr(graph_route, "_get_driver", lambda: driver)
    monkeypatch.setattr(
        comm_module,
        "CommunityCache",
        lambda *a, **kw: CommunityCache(redis_client=fake_redis),  # type: ignore[arg-type]
    )

    # In-memory SQLite for /entities/{entity_id}/chunks + related_answers
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)

    async with factory() as session:
        session.add(
            DocumentRecord(
                doc_id="doc_alice_priv",
                title="Alice Private Doc",
                content="AliceSecretVault info",
                owner_user_id="usr_alice_01",
                source_tier=1,
                source_uri="alice.md",
            )
        )
        session.add(
            ChunkRecord(
                chunk_id="chk_alice_priv",
                doc_id="doc_alice_priv",
                chunk_index=0,
                text="AliceSecretVault belongs to Alice.",
                owner_user_id="usr_alice_01",
                source_tier=1,
                source_uri="alice.md",
            )
        )
        session.add(
            QueryRecord(
                query_id="qry_alice",
                owner_user_id="usr_alice_01",
                raw_query="What is AliceSecretVault?",
                query_hash="h_alice",
                acl_scope=ACLScope.owner("usr_alice_01").model_dump(mode="json"),
            )
        )
        session.add(
            AnswerRecord(
                answer_id="ans_alice",
                query_id="qry_alice",
                owner_user_id="usr_alice_01",
                content="AliceSecretVault is private.",
                source="docs",
                acl_scope=ACLScope.owner("usr_alice_01").model_dump(mode="json"),
                citations=[{"chunk_id": "chk_alice_priv", "doc_id": "doc_alice_priv"}],
            )
        )
        session.add(
            EntityMentionRecord(
                entity_id="ent_pg",
                source_id="chat:query:qry_alice",
                source_kind="chat",
                owner_user_id="usr_alice_01",
                surface_form="PostgreSQL",
            )
        )
        session.add(
            QueryRecord(
                query_id="qry_public",
                owner_user_id=None,
                raw_query="What uses PostgreSQL?",
                query_hash="h_pub",
                acl_scope=ACLScope.public().model_dump(mode="json"),
            )
        )
        session.add(
            AnswerRecord(
                answer_id="ans_public",
                query_id="qry_public",
                owner_user_id=None,
                content="OutboxWorker uses PostgreSQL.",
                source="docs",
                acl_scope=ACLScope.public().model_dump(mode="json"),
                citations=[],
            )
        )
        session.add(
            EntityMentionRecord(
                entity_id="ent_pg",
                source_id="chat:query:qry_public",
                source_kind="chat",
                owner_user_id=None,
                surface_form="PostgreSQL",
            )
        )
        await session.commit()

        async def _override_db() -> AsyncGenerator[AsyncSession, None]:
            yield session

        app.dependency_overrides[get_db_session] = _override_db
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Groups for Alice vs Bob
                alice_groups = (
                    await client.get("/api/v1/graph/groups", headers={"X-Dev-User": "alice"})
                ).json()
                bob_groups = (
                    await client.get("/api/v1/graph/groups", headers={"X-Dev-User": "bob"})
                ).json()

                alice_names = {e["name"] for g in alice_groups["groups"] for e in g["top_entities"]}
                bob_names = {e["name"] for g in bob_groups["groups"] for e in g["top_entities"]}
                assert "AliceSecretVault" in alice_names
                assert "AliceSecretVault" not in bob_names
                assert bob_groups["total_entities"] < alice_groups["total_entities"]

                # 2. Bob cannot open Alice's private group or search Alice's private entity
                bob_search = (
                    await client.get(
                        "/api/v1/graph/search",
                        params={"q": "AliceSecretVault"},
                        headers={"X-Dev-User": "bob"},
                    )
                ).json()
                assert bob_search["results"] == []

                alice_search = (
                    await client.get(
                        "/api/v1/graph/search",
                        params={"q": "AliceSecretVault"},
                        headers={"X-Dev-User": "alice"},
                    )
                ).json()
                assert len(alice_search["results"]) == 1
                alice_gid = alice_search["results"][0]["group_id"]

                bob_group_fetch = await client.get(
                    f"/api/v1/graph/groups/{alice_gid}",
                    headers={"X-Dev-User": "bob"},
                )
                assert bob_group_fetch.status_code == 404

                # 3. 1-hop neighbors for ent_pg: cap=25, Bob never sees AliceSecretVault
                bob_neighbors = (
                    await client.get(
                        "/api/v1/graph/neighbors/ent_pg",
                        headers={"X-Dev-User": "bob"},
                    )
                ).json()
                assert bob_neighbors["truncated"] is True
                assert bob_neighbors["shown_neighbors"] == 25
                assert all(n["id"] != "ent_alice_secret" for n in bob_neighbors["nodes"])
                assert any(link["label"] == "CO_OCCURS" for link in bob_neighbors["links"])

                # Bob cannot query neighbors of Alice's private entity
                bob_priv_neighbors = await client.get(
                    "/api/v1/graph/neighbors/ent_alice_secret",
                    headers={"X-Dev-User": "bob"},
                )
                assert bob_priv_neighbors.status_code == 404

                # 4. Related answers in /entities/{entity_id}/chunks are ACL-filtered
                # Stub QdrantIndexer to avoid network
                class _EmptyQdrant:
                    async def get_chunks(self, _ids: list[str]) -> dict[str, Any]:
                        return {}

                    async def close(self) -> None:
                        return None

                monkeypatch.setattr(graph_route, "QdrantIndexer", _EmptyQdrant)
                bob_chunks = (
                    await client.get(
                        "/api/v1/graph/entities/ent_pg/chunks",
                        headers={"X-Dev-User": "bob"},
                    )
                ).json()
                bob_ans_ids = {a["answer_id"] for a in bob_chunks["related_answers"]}
                assert "ans_public" in bob_ans_ids
                assert "ans_alice" not in bob_ans_ids

                alice_chunks = (
                    await client.get(
                        "/api/v1/graph/entities/ent_pg/chunks",
                        headers={"X-Dev-User": "alice"},
                    )
                ).json()
                alice_ans_ids = {a["answer_id"] for a in alice_chunks["related_answers"]}
                assert {"ans_public", "ans_alice"} <= alice_ans_ids
        finally:
            app.dependency_overrides.clear()
    await engine.dispose()


def test_inter_group_bridge_edge_aggregation_and_acl() -> None:
    """Two dense clusters joined by one bridge edge produce 2 groups + 1 weighted inter-group edge."""
    entities: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    for i in range(4):
        entities.append(
            {"id": f"a_{i}", "name": f"Alpha {i}", "entity_type": "Concept", "is_public": True}
        )
        entities.append(
            {"id": f"b_{i}", "name": f"Beta {i}", "entity_type": "Concept", "is_public": True}
        )
    for i in range(4):
        for j in range(i + 1, 4):
            edges.append(
                {
                    "source": f"a_{i}",
                    "target": f"a_{j}",
                    "label": "CO_OCCURS",
                    "count": 6,
                    "is_public": True,
                }
            )
            edges.append(
                {
                    "source": f"b_{i}",
                    "target": f"b_{j}",
                    "label": "CO_OCCURS",
                    "count": 6,
                    "is_public": True,
                }
            )

    # Single CO_OCCURS bridge edge joining cluster A and cluster B with weight 7
    edges.append(
        {"source": "a_0", "target": "b_0", "label": "CO_OCCURS", "count": 7, "is_public": True}
    )

    # Private bridge/cluster belonging to Alice (must not leak to Bob)
    entities.append(
        {
            "id": "p_0",
            "name": "AlicePrivateNode",
            "entity_type": "Concept",
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        }
    )
    edges.append(
        {
            "source": "b_0",
            "target": "p_0",
            "label": "CO_OCCURS",
            "count": 9,
            "owner_user_id": "usr_alice_01",
            "is_public": False,
        }
    )

    public_entities = [e for e in entities if e.get("is_public")]
    public_edges = [e for e in edges if e.get("is_public")]
    res = compute_entity_communities(public_entities, public_edges)

    assert len(res.groups) == 2
    assert res.unconnected_count == 0
    assert len(res.inter_group_edges) == 1
    assert res.inter_group_edges[0].weight == 7
    assert "AlicePrivateNode" not in res.entities_by_id


@pytest.mark.anyio
async def test_singletons_collapse_into_unconnected_group_excluded_from_louvain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entities with no visible edges collapse into one Unconnected group excluded from Louvain."""
    entities = [
        {"id": "c1", "name": "Core A", "entity_type": "Software", "is_public": True},
        {"id": "c2", "name": "Core B", "entity_type": "Software", "is_public": True},
        {"id": "iso_1", "name": "Lonely Alpha", "entity_type": "Concept", "is_public": True},
        {"id": "iso_2", "name": "Lonely Beta", "entity_type": "Concept", "is_public": True},
        {"id": "iso_3", "name": "Lonely Gamma", "entity_type": "Concept", "is_public": True},
    ]
    edges = [
        {"source": "c1", "target": "c2", "label": "CO_OCCURS", "count": 5, "is_public": True},
    ]

    graph = compute_entity_communities(entities, edges)
    assert graph.unconnected_count == 3
    assert len(graph.groups) == 2  # 1 connected community + 1 Unconnected group
    connected_groups = [g for g in graph.groups if not g.is_unconnected]
    unconnected_groups = [g for g in graph.groups if g.is_unconnected]
    assert len(connected_groups) == 1
    assert connected_groups[0].size == 2
    assert len(unconnected_groups) == 1
    ug = unconnected_groups[0]
    assert ug.group_id == comm_module.UNCONNECTED_GROUP_ID
    assert ug.label == "Unconnected"
    assert ug.size == 3
    assert set(ug.member_ids) == {"iso_1", "iso_2", "iso_3"}

    # Endpoint check: /groups reports unconnected_count & /groups/grp_unconnected expands them
    driver = _FakeDriver(entities, edges)
    fake_cache = CommunityCache(redis_client=FakeRedis())  # type: ignore[arg-type]
    monkeypatch.setattr(graph_route, "_get_driver", lambda: driver)
    monkeypatch.setattr(
        graph_route,
        "get_or_compute_communities",
        lambda filt, driver=None: get_or_compute_communities(filt, cache=fake_cache, driver=driver),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        groups_resp = (
            await client.get("/api/v1/graph/groups", headers={"X-Dev-User": "bob"})
        ).json()
        assert groups_resp["unconnected_count"] == 3
        assert any(
            g["group_id"] == "grp_unconnected" and g["is_unconnected"] is True
            for g in groups_resp["groups"]
        )

        detail_resp = (
            await client.get("/api/v1/graph/groups/grp_unconnected", headers={"X-Dev-User": "bob"})
        ).json()
        assert detail_resp["label"] == "Unconnected"
        assert {n["id"] for n in detail_resp["nodes"]} == {"iso_1", "iso_2", "iso_3"}
        assert detail_resp["links"] == []
