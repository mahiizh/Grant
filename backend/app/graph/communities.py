"""ACL-filtered community detection and Redis caching for the 2D Graph Explorer.

Communities are always computed strictly on the caller's visible entity subgraph
(ACL-filtered entities and edges in Neo4j, with ``SAME_AS`` endpoint checks),
never on the global graph. Results are cached in Redis keyed by the caller's
owner/public ``index_version``, ``acl_scope.scope_key()``, admin flag, and
algorithm version so private mutations never leak and invalidations apply
immediately.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import networkx as nx  # type: ignore[import-untyped]
import redis
from neo4j import AsyncDriver, AsyncGraphDatabase

from app.cache.exact import _owner_version_key
from app.cache.keys import DEFAULT_INDEX_VERSION
from app.core.acl import ACLScope
from app.core.config import get_settings
from app.core.store_guard import assert_writable_stores
from app.graph.retrievers import GraphRetriever, same_as_traversal_clause
from app.retrieval.filters import RetrievalFilter

logger = logging.getLogger(__name__)

COMMUNITY_ALGO_VERSION = "louvain-v2"
DEFAULT_COMMUNITY_SEED = 42
DEFAULT_GROUP_MEMBER_CAP = 150
DEFAULT_NEIGHBOR_CAP = 25
GROUP_CACHE_TTL_SECONDS = 6 * 60 * 60
UNCONNECTED_GROUP_ID = "grp_unconnected"
UNCONNECTED_GROUP_LABEL = "Unconnected"


@dataclass(frozen=True)
class GroupEntityMember:
    id: str
    name: str
    entity_type: str
    weighted_degree: int
    degree: int
    aliases: list[str] = field(default_factory=list)
    ingested_at: str | None = None
    source_kind: str | None = None
    source_kinds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "entity_type": self.entity_type,
            "weighted_degree": self.weighted_degree,
            "degree": self.degree,
            "aliases": list(self.aliases),
            "ingested_at": self.ingested_at,
            "source_kind": self.source_kind,
            "source_kinds": list(self.source_kinds),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GroupEntityMember:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            entity_type=str(data.get("entity_type") or "Concept"),
            weighted_degree=int(data.get("weighted_degree") or 0),
            degree=int(data.get("degree") or 0),
            aliases=[str(a) for a in (data.get("aliases") or []) if str(a).strip()],
            ingested_at=data.get("ingested_at"),
            source_kind=data.get("source_kind"),
            source_kinds=[str(k) for k in (data.get("source_kinds") or []) if str(k).strip()],
        )


@dataclass(frozen=True)
class EntityEdge:
    source: str
    target: str
    label: str
    weight: int = 1
    count: int | None = None
    ingested_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "label": self.label,
            "weight": self.weight,
            "count": self.count,
            "ingested_at": self.ingested_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntityEdge:
        return cls(
            source=str(data["source"]),
            target=str(data["target"]),
            label=str(data.get("label") or "RELATES_TO"),
            weight=int(data.get("weight") or 1),
            count=int(data["count"]) if data.get("count") is not None else None,
            ingested_at=data.get("ingested_at"),
        )


@dataclass(frozen=True)
class EntityGroup:
    group_id: str
    label: str
    size: int
    top_entities: list[GroupEntityMember]
    member_ids: list[str]
    is_unconnected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "label": self.label,
            "size": self.size,
            "top_entities": [m.to_dict() for m in self.top_entities],
            "member_ids": list(self.member_ids),
            "is_unconnected": self.is_unconnected,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntityGroup:
        return cls(
            group_id=str(data["group_id"]),
            label=str(data["label"]),
            size=int(data["size"]),
            top_entities=[GroupEntityMember.from_dict(m) for m in data.get("top_entities", [])],
            member_ids=[str(mid) for mid in data.get("member_ids", [])],
            is_unconnected=bool(data.get("is_unconnected", False)),
        )


@dataclass(frozen=True)
class InterGroupEdge:
    source: str
    target: str
    weight: int

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "target": self.target, "weight": self.weight}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InterGroupEdge:
        return cls(
            source=str(data["source"]),
            target=str(data["target"]),
            weight=int(data["weight"]),
        )


@dataclass
class CommunityGraph:
    """Computed visible community topology for one ACL-scoped caller."""

    groups: list[EntityGroup]
    inter_group_edges: list[InterGroupEdge]
    entities_by_id: dict[str, GroupEntityMember]
    entity_edges: list[EntityEdge]
    entity_to_group: dict[str, str]
    total_entities: int
    total_edges: int
    unconnected_count: int = 0
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "groups": [g.to_dict() for g in self.groups],
            "inter_group_edges": [e.to_dict() for e in self.inter_group_edges],
            "entities": {eid: m.to_dict() for eid, m in self.entities_by_id.items()},
            "entity_edges": [e.to_dict() for e in self.entity_edges],
            "entity_to_group": dict(self.entity_to_group),
            "total_entities": self.total_entities,
            "total_edges": self.total_edges,
            "unconnected_count": self.unconnected_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, cached: bool = False) -> CommunityGraph:
        return cls(
            groups=[EntityGroup.from_dict(g) for g in data.get("groups", [])],
            inter_group_edges=[
                InterGroupEdge.from_dict(e) for e in data.get("inter_group_edges", [])
            ],
            entities_by_id={
                str(eid): GroupEntityMember.from_dict(m)
                for eid, m in (data.get("entities") or {}).items()
            },
            entity_edges=[EntityEdge.from_dict(e) for e in data.get("entity_edges", [])],
            entity_to_group={
                str(eid): str(gid) for eid, gid in (data.get("entity_to_group") or {}).items()
            },
            total_entities=int(data.get("total_entities") or 0),
            total_edges=int(data.get("total_edges") or 0),
            unconnected_count=int(data.get("unconnected_count") or 0),
            cached=cached,
        )

    def get_group_detail(
        self, group_id: str, *, cap: int = DEFAULT_GROUP_MEMBER_CAP
    ) -> tuple[EntityGroup, list[GroupEntityMember], list[EntityEdge], bool] | None:
        group = next((g for g in self.groups if g.group_id == group_id), None)
        if group is None:
            return None
        bounded = max(1, cap)
        truncated = len(group.member_ids) > bounded
        selected_ids = group.member_ids[:bounded]
        selected_set = set(selected_ids)
        members = [self.entities_by_id[mid] for mid in selected_ids if mid in self.entities_by_id]
        intra_edges = [
            edge
            for edge in self.entity_edges
            if edge.source in selected_set and edge.target in selected_set
        ]
        return group, members, intra_edges, truncated


def _edge_weight(edge: dict[str, Any]) -> int:
    """Use CO_OCCURS count as Louvain weight; default 1 for other relations."""
    label = str(edge.get("label") or edge.get("relation_type") or "RELATES_TO").upper()
    raw_count = edge.get("count")
    if raw_count is None:
        raw_count = edge.get("weight")
    try:
        parsed = int(raw_count) if raw_count is not None else 1
    except (TypeError, ValueError):
        parsed = 1
    if label == "CO_OCCURS":
        return max(1, parsed)
    return max(1, parsed)


def _stable_group_id(member_ids: Sequence[str]) -> str:
    joined = "|".join(sorted(member_ids))
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:10]
    return f"grp_{digest}"


def compute_entity_communities(
    entities: Sequence[dict[str, Any]],
    edges: Sequence[dict[str, Any]],
    *,
    seed: int = DEFAULT_COMMUNITY_SEED,
) -> CommunityGraph:
    """Deterministically cluster an ACL-filtered visible entity subgraph via Louvain."""
    raw_nodes: dict[str, dict[str, Any]] = {}
    for row in sorted(entities, key=lambda item: str(item.get("id") or "")):
        eid = str(row.get("id") or "").strip()
        if not eid:
            continue
        raw_nodes[eid] = {
            "id": eid,
            "name": str(row.get("name") or eid),
            "entity_type": str(row.get("entity_type") or row.get("type") or "Concept"),
            "aliases": [str(a) for a in (row.get("aliases") or []) if str(a).strip()],
            "ingested_at": row.get("ingested_at"),
            "source_kind": row.get("source_kind"),
            "source_kinds": [str(k) for k in (row.get("source_kinds") or []) if str(k).strip()],
        }

    if not raw_nodes:
        return CommunityGraph(
            groups=[],
            inter_group_edges=[],
            entities_by_id={},
            entity_edges=[],
            entity_to_group={},
            total_entities=0,
            total_edges=0,
            cached=False,
        )

    graph = nx.Graph()
    for eid in sorted(raw_nodes):
        graph.add_node(eid)

    normalized_edges: list[EntityEdge] = []
    seen_typed_edges: dict[tuple[str, str, str], EntityEdge] = {}

    for row in edges:
        src = str(row.get("source") or "").strip()
        tgt = str(row.get("target") or "").strip()
        if not src or not tgt or src == tgt:
            continue
        if src not in raw_nodes or tgt not in raw_nodes:
            continue
        label = str(row.get("label") or row.get("relation_type") or "RELATES_TO").upper()
        weight = _edge_weight(row)
        raw_count = row.get("count")
        count_val = int(raw_count) if raw_count is not None else None

        # Aggregate undirected Louvain graph weight across parallel/multi-doc edges.
        if graph.has_edge(src, tgt):
            graph[src][tgt]["weight"] += weight
        else:
            graph.add_edge(src, tgt, weight=weight)

        # Preserve one typed edge per canonical pair+label for canvas rendering.
        a, b = (src, tgt) if src <= tgt else (tgt, src)
        edge_key = (a, b, label)
        prev = seen_typed_edges.get(edge_key)
        if prev is None:
            seen_typed_edges[edge_key] = EntityEdge(
                source=src,
                target=tgt,
                label=label,
                weight=weight,
                count=count_val,
                ingested_at=row.get("ingested_at"),
            )
        else:
            merged_count = (
                (prev.count or 0) + (count_val or 0)
                if (prev.count is not None or count_val is not None)
                else None
            )
            seen_typed_edges[edge_key] = EntityEdge(
                source=prev.source,
                target=prev.target,
                label=label,
                weight=prev.weight + weight,
                count=merged_count,
                ingested_at=prev.ingested_at or row.get("ingested_at"),
            )

    normalized_edges = sorted(
        seen_typed_edges.values(),
        key=lambda e: (-e.weight, e.source, e.target, e.label),
    )

    connected_ids = [eid for eid in sorted(raw_nodes) if graph.degree(eid) > 0]
    singleton_ids = [eid for eid in sorted(raw_nodes) if graph.degree(eid) == 0]

    # Exclude zero-edge singletons from Louvain so they do not fragment topic clusters.
    if connected_ids and graph.number_of_edges() > 0:
        connected_subgraph = graph.subgraph(connected_ids)
        communities = list(
            nx.community.louvain_communities(connected_subgraph, weight="weight", seed=seed)
        )
    else:
        communities = []

    # Build member objects with weighted degree across the visible graph.
    entities_by_id: dict[str, GroupEntityMember] = {}
    for eid, info in raw_nodes.items():
        w_deg = sum(int(data.get("weight", 1)) for _, _, data in graph.edges(eid, data=True))
        deg = int(graph.degree(eid))
        entities_by_id[eid] = GroupEntityMember(
            id=eid,
            name=info["name"],
            entity_type=info["entity_type"],
            weighted_degree=w_deg,
            degree=deg,
            aliases=info["aliases"],
            ingested_at=info["ingested_at"],
            source_kind=info["source_kind"],
            source_kinds=info["source_kinds"],
        )

    groups: list[EntityGroup] = []
    entity_to_group: dict[str, str] = {}
    for comm in communities:
        ordered_members = sorted(
            (entities_by_id[eid] for eid in comm if eid in entities_by_id),
            key=lambda m: (-m.weighted_degree, -m.degree, m.name.lower(), m.id),
        )
        if not ordered_members:
            continue
        member_ids = [m.id for m in ordered_members]
        group_id = _stable_group_id(member_ids)
        top_entities = ordered_members[:3]
        label = " · ".join(m.name for m in top_entities)
        groups.append(
            EntityGroup(
                group_id=group_id,
                label=label,
                size=len(ordered_members),
                top_entities=top_entities,
                member_ids=member_ids,
                is_unconnected=False,
            )
        )
        for mid in member_ids:
            entity_to_group[mid] = group_id

    if singleton_ids:
        ordered_singletons = sorted(
            (entities_by_id[eid] for eid in singleton_ids if eid in entities_by_id),
            key=lambda m: (m.name.lower(), m.id),
        )
        singleton_member_ids = [m.id for m in ordered_singletons]
        groups.append(
            EntityGroup(
                group_id=UNCONNECTED_GROUP_ID,
                label=UNCONNECTED_GROUP_LABEL,
                size=len(ordered_singletons),
                top_entities=ordered_singletons[:3],
                member_ids=singleton_member_ids,
                is_unconnected=True,
            )
        )
        for mid in singleton_member_ids:
            entity_to_group[mid] = UNCONNECTED_GROUP_ID

    groups.sort(key=lambda g: (1 if g.is_unconnected else 0, -g.size, g.label.lower(), g.group_id))

    inter_weights: dict[tuple[str, str], int] = {}
    for u, v, data in graph.edges(data=True):
        gu = entity_to_group.get(str(u))
        gv = entity_to_group.get(str(v))
        if not gu or not gv or gu == gv:
            continue
        pair = (gu, gv) if gu < gv else (gv, gu)
        inter_weights[pair] = inter_weights.get(pair, 0) + int(data.get("weight", 1))

    inter_group_edges = [
        InterGroupEdge(source=src, target=tgt, weight=weight)
        for (src, tgt), weight in sorted(
            inter_weights.items(), key=lambda item: (-item[1], item[0][0], item[0][1])
        )
    ]

    return CommunityGraph(
        groups=groups,
        inter_group_edges=inter_group_edges,
        entities_by_id=entities_by_id,
        entity_edges=normalized_edges,
        entity_to_group=entity_to_group,
        total_entities=len(entities_by_id),
        total_edges=len(normalized_edges),
        unconnected_count=len(singleton_ids),
        cached=False,
    )


class CommunityCache:
    """Redis cache for ACL-scoped community graphs keyed by owner index_version."""

    def __init__(self, redis_client: redis.Redis | None = None, enabled: bool = True) -> None:
        settings = get_settings()
        self.enabled = enabled
        self.client: redis.Redis | None = None
        if not self.enabled:
            return
        if redis_client is not None:
            self.client = redis_client
            return
        assert_writable_stores(settings)
        try:
            self.client = redis.Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
            )
        except Exception as exc:
            logger.warning("Failed connecting to Redis for CommunityCache: %s", exc)
            self.client = None

    def _read_index_version(self, owner_user_id: str | None) -> int:
        if not self.enabled or self.client is None:
            return DEFAULT_INDEX_VERSION
        try:
            raw = self.client.get(_owner_version_key(owner_user_id))
            return int(raw) if raw is not None else DEFAULT_INDEX_VERSION
        except Exception as exc:
            logger.warning("Failed reading index_version for %s: %s", owner_user_id, exc)
            return DEFAULT_INDEX_VERSION

    def cache_key(
        self,
        *,
        owner_user_id: str | None,
        acl_scope: ACLScope,
        is_admin: bool,
    ) -> str:
        """Build a scope- and version-isolated Redis key for one caller."""
        owner_ver = self._read_index_version(owner_user_id)
        public_ver = self._read_index_version(None)
        role = "admin" if is_admin else "user"
        raw = "|".join(
            (
                COMMUNITY_ALGO_VERSION,
                role,
                owner_user_id or "anon",
                str(owner_ver),
                str(public_ver),
                acl_scope.scope_key(),
            )
        )
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return f"graph_groups:{COMMUNITY_ALGO_VERSION}:{digest}"

    def get(
        self,
        *,
        owner_user_id: str | None,
        acl_scope: ACLScope,
        is_admin: bool,
    ) -> CommunityGraph | None:
        if not self.enabled or self.client is None:
            return None
        key = self.cache_key(
            owner_user_id=owner_user_id,
            acl_scope=acl_scope,
            is_admin=is_admin,
        )
        try:
            raw = self.client.get(key)
            if not raw:
                return None
            raw_str = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            return CommunityGraph.from_dict(json.loads(raw_str), cached=True)
        except Exception as exc:
            logger.warning("CommunityCache get failed: %s", exc)
            return None

    def set(
        self,
        graph: CommunityGraph,
        *,
        owner_user_id: str | None,
        acl_scope: ACLScope,
        is_admin: bool,
        ttl_seconds: int = GROUP_CACHE_TTL_SECONDS,
    ) -> str:
        key = self.cache_key(
            owner_user_id=owner_user_id,
            acl_scope=acl_scope,
            is_admin=is_admin,
        )
        if not self.enabled or self.client is None:
            return key
        try:
            self.client.set(key, json.dumps(graph.to_dict()), ex=ttl_seconds)
        except Exception as exc:
            logger.warning("CommunityCache set failed: %s", exc)
        return key


async def fetch_visible_entity_graph(
    filter_criteria: RetrievalFilter,
    *,
    driver: AsyncDriver | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch only the caller's ACL-filtered Entity nodes and Entity-Entity edges."""
    settings = get_settings()
    owns_driver = driver is None
    if driver is None:
        assert_writable_stores(settings)
        driver = AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )

    node_pred, node_params = filter_criteria.to_cypher_predicate("e")
    a_pred, edge_params = filter_criteria.to_cypher_predicate("a")
    b_pred, _ = filter_criteria.to_cypher_predicate("b")
    r_pred, _ = filter_criteria.to_cypher_predicate("r")
    same_as_pred, same_as_params = same_as_traversal_clause(
        filter_criteria,
        source_alias="a",
        target_alias="b",
        rel_alias="r",
    )
    edge_params.update(same_as_params)

    node_cypher = f"""
    MATCH (e:Entity)
    WHERE {node_pred}
    RETURN e.id AS id,
           coalesce(e.name, e.id) AS name,
           coalesce(e.entity_type, 'Concept') AS entity_type,
           coalesce(e.aliases, []) AS aliases,
           e.ingested_at AS ingested_at,
           e.source_kind AS source_kind,
           coalesce(e.source_kinds, []) AS source_kinds
    """
    edge_cypher = f"""
    MATCH (a:Entity)-[r]->(b:Entity)
    WHERE a.id <> b.id
      AND {a_pred}
      AND {b_pred}
      AND {r_pred}
      AND {same_as_pred}
    RETURN a.id AS source,
           b.id AS target,
           type(r) AS label,
           r.count AS count,
           r.ingested_at AS ingested_at
    """
    try:
        async with driver.session(database=settings.NEO4J_DATABASE) as session:
            node_rows = await (await session.run(node_cypher, **node_params)).data()
            edge_rows = await (await session.run(edge_cypher, **edge_params)).data()
    finally:
        if owns_driver:
            await driver.close()

    return node_rows, edge_rows


async def get_or_compute_communities(
    filter_criteria: RetrievalFilter,
    *,
    cache: CommunityCache | None = None,
    driver: AsyncDriver | None = None,
) -> CommunityGraph:
    """Return the caller's cached or freshly computed visible community graph."""
    owns_cache = cache is None
    active_cache = cache or CommunityCache()
    try:
        cached = active_cache.get(
            owner_user_id=filter_criteria.owner_user_id,
            acl_scope=filter_criteria.acl_scope,
            is_admin=filter_criteria.is_admin,
        )
        if cached is not None:
            return cached

        entities, edges = await fetch_visible_entity_graph(filter_criteria, driver=driver)
        computed = compute_entity_communities(entities, edges)
        active_cache.set(
            computed,
            owner_user_id=filter_criteria.owner_user_id,
            acl_scope=filter_criteria.acl_scope,
            is_admin=filter_criteria.is_admin,
        )
        return computed
    finally:
        if owns_cache and active_cache.client is not None:
            with contextlib.suppress(Exception):
                active_cache.client.close()


def _allowed_qdrant_scope_keys(filter_criteria: RetrievalFilter) -> list[str]:
    keys: set[str] = {ACLScope.public().scope_key()}
    if filter_criteria.owner_user_id:
        keys.add(ACLScope.owner(filter_criteria.owner_user_id).scope_key())
    for shared in filter_criteria._viewer_shared_scopes():
        keys.add(ACLScope.shared(shared).scope_key())
    if filter_criteria.acl_scope.scope_key() not in {"public", "deny"}:
        keys.add(filter_criteria.acl_scope.scope_key())
    return sorted(keys)


async def search_visible_entities(
    query: str,
    filter_criteria: RetrievalFilter,
    community_graph: CommunityGraph,
    *,
    limit: int = 15,
    driver: AsyncDriver | None = None,
    entity_index: Any | None = None,
) -> list[dict[str, Any]]:
    """Search visible entities using Neo4j substring match and Qdrant entity vectors."""
    cleaned = query.strip()
    if not cleaned:
        return []

    hits: dict[str, dict[str, Any]] = {}

    def _add_hit(entity_id: str, score: float) -> None:
        member = community_graph.entities_by_id.get(entity_id)
        group_id = community_graph.entity_to_group.get(entity_id)
        if member is None or not group_id:
            return
        group = next((g for g in community_graph.groups if g.group_id == group_id), None)
        existing = hits.get(entity_id)
        if existing is not None and existing["score"] >= score:
            return
        hits[entity_id] = {
            "entity_id": member.id,
            "name": member.name,
            "entity_type": member.entity_type,
            "group_id": group_id,
            "group_label": group.label if group else member.name,
            "degree": member.degree,
            "weighted_degree": member.weighted_degree,
            "score": round(float(score), 4),
        }

    # 1. Reuse GraphRetriever.search_entities (Neo4j ACL-filtered name search)
    owns_driver = driver is None
    if driver is not None or not community_graph.entities_by_id:
        retriever = GraphRetriever(driver=driver, enabled=driver is not None)
    else:
        retriever = GraphRetriever(enabled=True)
    try:
        if retriever.driver is not None:
            neo_rows = await retriever.search_entities(
                cleaned, top_k=limit, filter_criteria=filter_criteria
            )
            for row in neo_rows:
                eid = str(row.get("id") or "")
                if eid:
                    _add_hit(eid, 1.0)
    except Exception as exc:
        logger.debug("Neo4j search_entities skipped or failed: %s", exc)
    finally:
        if owns_driver and retriever.driver is not None:
            await retriever.close()

    # 2. Check visible aliases / substring matches directly on the visible subgraph
    q_lower = cleaned.lower()
    for member in community_graph.entities_by_id.values():
        if q_lower in member.name.lower() or any(
            q_lower in alias.lower() for alias in member.aliases
        ):
            exact_bonus = 1.1 if member.name.lower() == q_lower else 0.95
            _add_hit(member.id, exact_bonus)

    # 3. Semantic search against Qdrant grant_entities filtered by permitted scopes
    try:
        from qdrant_client import models as qmodels

        from app.indexing.qdrant_indexer import EntityVectorIndex

        owns_index = entity_index is None
        index = entity_index or EntityVectorIndex()
        try:
            query_vec = await index.embedding_service.aembed_query_dense(cleaned)
            flt = None
            if not filter_criteria.is_admin:
                allowed_keys = _allowed_qdrant_scope_keys(filter_criteria)
                flt = qmodels.Filter(
                    must=[
                        qmodels.FieldCondition(
                            key="scope_key",
                            match=qmodels.MatchAny(any=allowed_keys),
                        )
                    ]
                )
            res = await index.client.query_points(
                collection_name=index.collection_name,
                query=query_vec,
                query_filter=flt,
                limit=limit,
                with_payload=True,
            )
            for point in getattr(res, "points", []) or []:
                payload = dict(getattr(point, "payload", None) or {})
                eid = str(payload.get("entity_id") or "")
                score = float(getattr(point, "score", 0.0) or 0.0)
                if eid and score >= 0.45:
                    _add_hit(eid, score)
        finally:
            if owns_index:
                await index.close()
    except Exception as exc:
        logger.debug("Qdrant grant_entities search skipped or failed: %s", exc)

    ordered = sorted(
        hits.values(),
        key=lambda item: (-item["score"], -item["weighted_degree"], item["name"].lower()),
    )
    return ordered[:limit]


async def fetch_visible_entity_neighbors(
    entity_id: str,
    filter_criteria: RetrievalFilter,
    community_graph: CommunityGraph,
    *,
    cap: int = DEFAULT_NEIGHBOR_CAP,
    driver: AsyncDriver | None = None,
) -> tuple[GroupEntityMember, list[GroupEntityMember], list[EntityEdge], int, bool] | None:
    """Return ACL-filtered 1-hop entity neighbors and relation types for ``entity_id``."""
    center = community_graph.entities_by_id.get(entity_id)
    if center is None:
        return None

    bounded = max(1, cap)
    settings = get_settings()
    owns_driver = driver is None
    if driver is None:
        assert_writable_stores(settings)
        driver = AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )

    center_pred, params = filter_criteria.to_cypher_predicate("a")
    neighbor_pred, _ = filter_criteria.to_cypher_predicate("b")
    rel_pred, _ = filter_criteria.to_cypher_predicate("r")
    same_as_pred, same_as_params = same_as_traversal_clause(
        filter_criteria,
        source_alias="a",
        target_alias="b",
        rel_alias="r",
    )
    params.update(same_as_params)

    cypher = f"""
    MATCH (a:Entity {{id: $entity_id}})-[r]-(b:Entity)
    WHERE a.id <> b.id
      AND {center_pred}
      AND {neighbor_pred}
      AND {rel_pred}
      AND {same_as_pred}
    RETURN b.id AS id,
           coalesce(b.name, b.id) AS name,
           coalesce(b.entity_type, 'Concept') AS entity_type,
           coalesce(b.aliases, []) AS aliases,
           b.ingested_at AS ingested_at,
           b.source_kind AS source_kind,
           coalesce(b.source_kinds, []) AS source_kinds,
           startNode(r).id AS source,
           endNode(r).id AS target,
           type(r) AS label,
           r.count AS count,
           r.ingested_at AS rel_ingested_at
    ORDER BY coalesce(r.count, 1) DESC, b.id ASC
    """
    try:
        async with driver.session(database=settings.NEO4J_DATABASE) as session:
            rows = await (await session.run(cypher, entity_id=entity_id, **params)).data()
    finally:
        if owns_driver:
            await driver.close()

    neighbors_by_id: dict[str, GroupEntityMember] = {}
    edges_by_key: dict[tuple[str, str, str], EntityEdge] = {}
    for row in rows:
        nid = str(row.get("id") or "")
        if not nid or nid == entity_id:
            continue
        if nid not in neighbors_by_id:
            member = community_graph.entities_by_id.get(nid)
            if member is None:
                member = GroupEntityMember(
                    id=nid,
                    name=str(row.get("name") or nid),
                    entity_type=str(row.get("entity_type") or "Concept"),
                    weighted_degree=0,
                    degree=1,
                    aliases=[str(a) for a in (row.get("aliases") or []) if str(a).strip()],
                    ingested_at=row.get("ingested_at"),
                    source_kind=row.get("source_kind"),
                    source_kinds=[
                        str(k) for k in (row.get("source_kinds") or []) if str(k).strip()
                    ],
                )
            neighbors_by_id[nid] = member

        src = str(row.get("source") or entity_id)
        tgt = str(row.get("target") or nid)
        label = str(row.get("label") or "RELATES_TO").upper()
        weight = _edge_weight({"label": label, "count": row.get("count")})
        count_val = int(row["count"]) if row.get("count") is not None else None
        key = (src, tgt, label)
        if key not in edges_by_key:
            edges_by_key[key] = EntityEdge(
                source=src,
                target=tgt,
                label=label,
                weight=weight,
                count=count_val,
                ingested_at=row.get("rel_ingested_at"),
            )

    all_neighbors = list(neighbors_by_id.values())
    total_neighbors = len(all_neighbors)
    truncated = total_neighbors > bounded
    selected_neighbors = all_neighbors[:bounded]
    selected_ids = {m.id for m in selected_neighbors} | {entity_id}
    selected_edges = [
        edge
        for edge in edges_by_key.values()
        if edge.source in selected_ids and edge.target in selected_ids
    ]
    return center, selected_neighbors, selected_edges, total_neighbors, truncated
