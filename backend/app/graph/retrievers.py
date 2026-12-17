import logging
from typing import Any

from neo4j import AsyncDriver, AsyncGraphDatabase
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.acl import ACLScope
from app.core.config import get_settings
from app.core.store_guard import assert_writable_stores
from app.domain import Evidence
from app.observability.stage_timing import timed_async_stage
from app.retrieval.filters import RetrievalFilter

logger = logging.getLogger(__name__)


def _has_document_backing(candidate: dict[str, Any]) -> bool:
    """Only conversation entities grounded in a document may seed retrieval."""
    origin = str(candidate.get("origin") or "document").lower()
    if origin != "conversation":
        return True
    return bool(candidate.get("verified")) and bool(candidate.get("source_doc"))


def same_as_traversal_clause(
    filter_criteria: RetrievalFilter,
    *,
    source_alias: str = "a",
    target_alias: str = "b",
    rel_alias: str = "r",
) -> tuple[str, dict[str, Any]]:
    """Guard SAME_AS traversal by requiring both endpoint ACL predicates.

    SAME_AS records cross-scope identity; it must never become a bridge that
    exposes an entity (or its aliases) to a viewer who cannot see both ends.
    """
    source_pred, source_params = filter_criteria.to_cypher_predicate(source_alias)
    target_pred, target_params = filter_criteria.to_cypher_predicate(target_alias)
    params = {**source_params, **target_params}
    clause = f"(type({rel_alias}) <> 'SAME_AS' OR (({source_pred}) AND ({target_pred})))"
    return clause, params


class GraphRetriever:
    """Production Graph retriever executing Cypher multi-hop traversals over Neo4j."""

    def __init__(
        self,
        driver: AsyncDriver | None = None,
        entity_index: Any | None = None,
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self._entity_index = entity_index
        if not enabled:
            self.driver = driver
            return
        settings = get_settings()
        assert_writable_stores(settings)
        self.driver = driver or AsyncGraphDatabase.driver(
            settings.NEO4J_URI,
            auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
        )

    def _require_driver(self) -> AsyncDriver:
        if self.driver is None:
            raise RuntimeError("GraphRetriever driver is not initialized")
        return self.driver

    @staticmethod
    def _criteria(filter_criteria: RetrievalFilter | None) -> RetrievalFilter:
        """Default to a public-only filter when no caller identity is supplied."""
        return filter_criteria or RetrievalFilter()

    @timed_async_stage("neo4j")
    async def find_path(
        self,
        start_entity_name: str,
        target_entity_name: str,
        max_depth: int = 4,
        filter_criteria: RetrievalFilter | None = None,
    ) -> list[str] | None:
        """Find the shortest ACL-permitted path between two entities in Neo4j.

        ``shortestPath(... ) WHERE ALL(...)`` would only reject the single shortest
        path, not search for the shortest *allowed* one. The graph is small, so we
        enumerate bounded paths, filter them, and take the shortest survivor.
        """
        criteria = self._criteria(filter_criteria)
        node_pred, params = criteria.to_cypher_predicate("n")
        rel_pred, _ = criteria.to_cypher_predicate("r")
        start_pred, _ = criteria.to_cypher_predicate("a")
        target_pred, _ = criteria.to_cypher_predicate("b")
        same_as_pred, same_as_params = same_as_traversal_clause(
            criteria,
            source_alias="startNode(r)",
            target_alias="endNode(r)",
        )
        params.update(same_as_params)

        cypher = f"""
        MATCH (a:Entity), (b:Entity)
        WHERE toLower(a.name) = toLower($start)
          AND toLower(b.name) = toLower($target)
          AND {start_pred}
          AND {target_pred}
        MATCH path = (a)-[*..{max_depth}]-(b)
        WHERE ALL(n IN nodes(path) WHERE 'Entity' IN labels(n) AND {node_pred})
          AND ALL(r IN relationships(path) WHERE {rel_pred} AND {same_as_pred})
        RETURN [n IN nodes(path) | n.name] AS node_names,
               [r IN relationships(path) | type(r)] AS rel_types
        ORDER BY length(path)
        LIMIT 1
        """
        async with self._require_driver().session(
            database=get_settings().NEO4J_DATABASE
        ) as session:
            res = await session.run(
                cypher,
                start=start_entity_name.strip(),
                target=target_entity_name.strip(),
                **params,
            )
            record = await res.single()
            if not record:
                return None

            node_names = record["node_names"]
            rel_types = record["rel_types"]

            # Interleave node names and relationship predicates: [A, REL, B, REL, C]
            path_tokens: list[str] = []
            for i, name in enumerate(node_names):
                path_tokens.append(name)
                if i < len(rel_types):
                    path_tokens.append(rel_types[i])

            return path_tokens

    @timed_async_stage("neo4j")
    async def retrieve_path_evidence(
        self,
        path_tokens: list[str],
        top_k: int = 5,
        filter_criteria: RetrievalFilter | None = None,
        session: AsyncSession | None = None,
    ) -> list[Evidence]:
        """Resolve path entities to chunks via Postgres mentions and Qdrant payloads.

        Neo4j supplies only entity seeds and their ACL-permitted neighbours.
        Chunk text is never stored there: chunk ids come from Postgres
        ``entity_mentions`` and the payloads come from Qdrant by point id.
        """
        tokens = [str(token) for token in path_tokens if token]
        if not tokens:
            return []

        criteria = self._criteria(filter_criteria)
        entity_pred, params = criteria.to_cypher_predicate("e")
        neighbour_pred, neighbour_params = criteria.to_cypher_predicate("n")
        rel_pred, rel_params = criteria.to_cypher_predicate("r")
        params.update(neighbour_params)
        params.update(rel_params)
        params.update({"tokens": tokens, "limit": max(top_k * 4, 20)})

        entity_ids: list[str] = []
        async with self._require_driver().session(
            database=get_settings().NEO4J_DATABASE
        ) as driver_session:
            seed_res = await driver_session.run(
                f"""
                MATCH (e:Entity)
                WHERE (e.id IN $tokens OR e.name IN $tokens
                       OR any(alias IN coalesce(e.aliases, []) WHERE alias IN $tokens))
                  AND {entity_pred}
                RETURN DISTINCT e.id AS entity_id
                LIMIT $limit
                """,
                **params,
            )
            for row in await seed_res.data():
                if row.get("entity_id"):
                    entity_ids.append(str(row["entity_id"]))

            if entity_ids:
                neighbour_res = await driver_session.run(
                    f"""
                    MATCH (e:Entity)-[r:CO_OCCURS|VERSION_OF]-(n:Entity)
                    WHERE e.id IN $seed_ids
                      AND type(r) IN ['CO_OCCURS', 'VERSION_OF']
                      AND {neighbour_pred}
                      AND {rel_pred}
                    RETURN DISTINCT n.id AS entity_id
                    LIMIT $limit
                    """,
                    seed_ids=entity_ids,
                    **params,
                )
                seen = set(entity_ids)
                for row in await neighbour_res.data():
                    entity_id = row.get("entity_id")
                    if entity_id and str(entity_id) not in seen:
                        seen.add(str(entity_id))
                        entity_ids.append(str(entity_id))

        if not entity_ids:
            return []

        from sqlalchemy import select

        from app.db.models import EntityMentionRecord
        from app.indexing.qdrant_indexer import QdrantIndexer
        from app.retrieval.hybrid import HybridRetriever

        owns_session = session is None
        session_cm = None
        if owns_session:
            from app.db.postgres import get_session

            session_cm = get_session()
            session = await session_cm.__aenter__()
        assert session is not None

        qdrant = QdrantIndexer()
        try:
            chunk_rows = list(
                (
                    await session.execute(
                        select(EntityMentionRecord.chunk_id)
                        .where(
                            EntityMentionRecord.entity_id.in_(entity_ids),
                            EntityMentionRecord.chunk_id.is_not(None),
                        )
                        .distinct()
                        .limit(max(top_k * 8, 40))
                    )
                )
                .scalars()
                .all()
            )
            payloads = await qdrant.get_chunks([str(chunk_id) for chunk_id in chunk_rows])

            by_doc: dict[str, list[Evidence]] = {}
            for chunk_id, payload in payloads.items():
                ev = HybridRetriever._to_evidence(chunk_id, 0.95, payload, "graph", filter_criteria)
                if ev is None:
                    continue
                ev = ev.model_copy(update={"path": list(path_tokens)})
                by_doc.setdefault(ev.doc_id, []).append(ev)

            evidence_list: list[Evidence] = []
            while len(evidence_list) < top_k and any(by_doc.values()):
                for doc_id in list(by_doc.keys()):
                    if by_doc[doc_id]:
                        evidence_list.append(by_doc[doc_id].pop(0))
                        if len(evidence_list) >= top_k:
                            break
            return evidence_list
        finally:
            await qdrant.close()
            if session_cm is not None:
                await session_cm.__aexit__(None, None, None)

    @timed_async_stage("neo4j")
    async def search_entities(
        self,
        query: str,
        top_k: int = 5,
        filter_criteria: RetrievalFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Search ACL-permitted entities matching the query string in Neo4j."""
        criteria = self._criteria(filter_criteria)
        entity_pred, params = criteria.to_cypher_predicate("e")
        cypher = f"""
        MATCH (e:Entity)
        WHERE toLower(e.name) CONTAINS toLower($q)
          AND {entity_pred}
        RETURN e.id AS id, e.name AS name, e.entity_type AS type
        LIMIT $limit
        """
        async with self._require_driver().session(
            database=get_settings().NEO4J_DATABASE
        ) as session:
            res = await session.run(cypher, q=query.strip(), limit=top_k, **params)
            return await res.data()

    @timed_async_stage("entity_seeds")
    async def search_entity_seeds(
        self,
        query: str,
        top_k: int = 5,
        filter_criteria: RetrievalFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Find canonical entity seeds from the query via the entity vector index.

        Uses deterministic extraction on the Ask path (never GLiNER) and keeps
        the search inside the caller's owner scope unless the caller is admin.
        """
        from app.indexing.qdrant_indexer import EntityVectorIndex
        from app.ingestion.entity_resolution import type_group
        from app.ingestion.extraction import EntityRelationExtractor

        criteria = self._criteria(filter_criteria)
        mentions = EntityRelationExtractor.extract_from_text(query).entities
        cleaned_query = query.strip()
        if not mentions and not cleaned_query:
            return []

        # An owner-only scope with no owner credential must fail closed to the
        # public audience. Historically a missing owner disabled the filter and
        # leaked private entity seeds.
        visible_scope = criteria.acl_scope
        if not visible_scope.permits(
            owner_user_id=criteria.owner_user_id,
            shared_scopes=criteria._viewer_shared_scopes(),
            is_admin=criteria.is_admin,
        ):
            visible_scope = ACLScope.public()
        search_scope = None if criteria.is_admin else visible_scope

        owns_index = self._entity_index is None
        index = self._entity_index or EntityVectorIndex()
        owner_user_id = None if criteria.is_admin else criteria.owner_user_id
        threshold = get_settings().ENTITY_SEED_MIN_COSINE
        seeds: list[dict[str, Any]] = []
        seen: set[str] = set()
        fallback_seed_ids: list[str] = []
        try:
            for mention in mentions[:top_k]:
                candidates = await index.search_similar(
                    name=mention.name,
                    entity_type=mention.entity_type,
                    type_group=type_group(mention.entity_type),
                    owner_user_id=owner_user_id,
                    acl_scope=search_scope,
                    unfiltered=criteria.is_admin,
                    limit=top_k,
                    threshold=threshold,
                )
                for candidate in candidates:
                    entity_id = str(candidate.get("entity_id") or "")
                    if not entity_id or entity_id in seen:
                        continue
                    if not _has_document_backing(candidate):
                        continue
                    seen.add(entity_id)
                    seed = dict(candidate)
                    seed.setdefault("name", mention.name)
                    seed["_seed"] = mention.name
                    seeds.append(seed)
                    if len(seeds) >= top_k:
                        return seeds

            # Fallback: embed the full query directly across all entity type groups
            # so lowercase or paraphrased questions still resolve entity anchors.
            if len(seeds) < top_k and cleaned_query:
                fallback_candidates = await index.search_similar(
                    name=cleaned_query,
                    entity_type=None,
                    type_group=None,
                    owner_user_id=owner_user_id,
                    acl_scope=search_scope,
                    unfiltered=criteria.is_admin,
                    limit=top_k,
                    threshold=threshold,
                )
                for candidate in fallback_candidates:
                    entity_id = str(candidate.get("entity_id") or "")
                    if not entity_id or entity_id in seen:
                        continue
                    if not _has_document_backing(candidate):
                        continue
                    seen.add(entity_id)
                    seed = dict(candidate)
                    if not seed.get("name"):
                        fallback_seed_ids.append(entity_id)
                    seed["_seed"] = str(seed.get("name") or cleaned_query)
                    seeds.append(seed)
                    if len(seeds) >= top_k:
                        break

            # Resolve canonical Neo4j names for query-vector fallback hits whose
            # minimal Qdrant payload omits display names.
            if fallback_seed_ids and self.driver is not None and hasattr(self.driver, "session"):
                entity_pred, params = criteria.to_cypher_predicate("e")
                async with self.driver.session(database=get_settings().NEO4J_DATABASE) as session:
                    res = await session.run(
                        f"""
                        MATCH (e:Entity)
                        WHERE e.id IN $ids AND {entity_pred}
                        RETURN e.id AS id, e.name AS name, e.entity_type AS entity_type
                        """,
                        ids=fallback_seed_ids,
                        **params,
                    )
                    resolved = {str(row["id"]): row for row in await res.data() if row.get("id")}
                for seed in seeds:
                    info = resolved.get(str(seed.get("entity_id") or ""))
                    if info and info.get("name"):
                        seed["name"] = str(info["name"])
                        seed["_seed"] = str(info["name"])
                        if info.get("entity_type") and not seed.get("entity_type"):
                            seed["entity_type"] = str(info["entity_type"])
            for seed in seeds:
                seed.setdefault("name", cleaned_query)
        finally:
            if owns_index:
                await index.close()
        return seeds

    async def close(self) -> None:
        if self.driver is not None:
            await self.driver.close()
