import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from neo4j import AsyncGraphDatabase
from sqlalchemy import select

from app.api.schemas.graph import (
    GraphChunkItem,
    GraphEntityChunksResponse,
    GraphEntityNeighborsResponse,
    GraphGroupDetailResponse,
    GraphGroupEntitySummary,
    GraphGroupMemberNode,
    GraphGroupsResponse,
    GraphGroupSummary,
    GraphInterGroupEdge,
    GraphLink,
    GraphRelatedAnswer,
    GraphSearchHit,
    GraphSearchResponse,
)
from app.core.acl import ACLScope
from app.core.auth import AuthenticatedUser, get_current_user
from app.core.config import get_settings
from app.core.store_guard import assert_writable_stores
from app.db.models import AnswerRecord, EntityMentionRecord, QueryRecord
from app.db.postgres import get_db_session
from app.graph.communities import (
    DEFAULT_GROUP_MEMBER_CAP,
    DEFAULT_NEIGHBOR_CAP,
    GroupEntityMember,
    fetch_visible_entity_neighbors,
    get_or_compute_communities,
    search_visible_entities,
)
from app.indexing.qdrant_indexer import QdrantIndexer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/graph", tags=["graph"])


def _get_driver():
    settings = get_settings()
    assert_writable_stores(settings)
    return AsyncGraphDatabase.driver(
        settings.NEO4J_URI,
        auth=(settings.NEO4J_USER, settings.NEO4J_PASSWORD),
    )


def _member_to_schema(
    member: GroupEntityMember, *, group_id: str | None = None
) -> GraphGroupMemberNode:
    return GraphGroupMemberNode(
        id=member.id,
        name=member.name,
        type=member.entity_type.lower(),
        node_kind="entity",
        group_id=group_id,
        aliases=list(member.aliases),
        ingested_at=member.ingested_at,
        degree=member.degree,
        weighted_degree=member.weighted_degree,
        source_kind=member.source_kind,
        source_kinds=list(member.source_kinds),
        description=f"{member.name} ({member.entity_type})",
    )


def _answer_visible_to_user(
    answer: AnswerRecord,
    query: QueryRecord,
    current_user: AuthenticatedUser,
) -> bool:
    scope = (
        ACLScope.from_payload(answer.acl_scope)
        if isinstance(answer.acl_scope, dict) and answer.acl_scope
        else None
    )
    if scope is None:
        owner = answer.owner_user_id or query.owner_user_id
        scope = ACLScope.owner(owner) if owner else ACLScope(deny_all=True)
    return scope.permits(
        owner_user_id=current_user.user_id,
        shared_scopes=frozenset(current_user.shared_scopes),
        is_admin=current_user.is_admin,
    )


@router.get("/groups", response_model=GraphGroupsResponse)
async def get_graph_groups(
    scope: str | None = Query(None),
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> GraphGroupsResponse:
    """Return ACL-filtered Louvain entity communities, singletons group, and inter-group edges."""
    filter_criteria = current_user.to_retrieval_filter(scope)
    driver = _get_driver()
    try:
        community_graph = await get_or_compute_communities(filter_criteria, driver=driver)
    finally:
        await driver.close()

    groups = [
        GraphGroupSummary(
            group_id=group.group_id,
            label=group.label,
            size=group.size,
            top_entities=[
                GraphGroupEntitySummary(
                    id=entity.id,
                    name=entity.name,
                    entity_type=entity.entity_type,
                    weighted_degree=entity.weighted_degree,
                )
                for entity in group.top_entities
            ],
            is_unconnected=group.is_unconnected,
        )
        for group in community_graph.groups
    ]
    edges = [
        GraphInterGroupEdge(source=edge.source, target=edge.target, weight=edge.weight)
        for edge in community_graph.inter_group_edges
    ]
    return GraphGroupsResponse(
        groups=groups,
        edges=edges,
        total_entities=community_graph.total_entities,
        total_groups=len(groups),
        unconnected_count=community_graph.unconnected_count,
        cached=community_graph.cached,
    )


@router.get("/groups/{group_id}", response_model=GraphGroupDetailResponse)
async def get_graph_group_detail(
    group_id: str,
    scope: str | None = Query(None),
    limit: int = Query(DEFAULT_GROUP_MEMBER_CAP, ge=1, le=500),
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> GraphGroupDetailResponse:
    """Return member entities and intra-group edges for one community."""
    filter_criteria = current_user.to_retrieval_filter(scope)
    driver = _get_driver()
    try:
        community_graph = await get_or_compute_communities(filter_criteria, driver=driver)
    finally:
        await driver.close()

    detail = community_graph.get_group_detail(group_id, cap=limit)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found.")

    group, members, intra_edges, truncated = detail
    return GraphGroupDetailResponse(
        group_id=group.group_id,
        label=group.label,
        size=group.size,
        nodes=[_member_to_schema(member, group_id=group.group_id) for member in members],
        links=[
            GraphLink(
                source=edge.source,
                target=edge.target,
                label=edge.label,
                count=edge.count,
                ingested_at=edge.ingested_at,
            )
            for edge in intra_edges
        ],
        total_nodes=group.size,
        shown_nodes=len(members),
        truncated=truncated,
    )


@router.get("/search", response_model=GraphSearchResponse)
async def search_graph_entities(
    q: str = Query(..., min_length=1),
    scope: str | None = Query(None),
    limit: int = Query(15, ge=1, le=50),
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> GraphSearchResponse:
    """Search ACL-filtered entities (Neo4j + Qdrant entity vectors) with their group_id."""
    filter_criteria = current_user.to_retrieval_filter(scope)
    driver = _get_driver()
    try:
        community_graph = await get_or_compute_communities(filter_criteria, driver=driver)
        matches = await search_visible_entities(
            q,
            filter_criteria,
            community_graph,
            limit=limit,
            driver=driver,
        )
    finally:
        await driver.close()

    return GraphSearchResponse(
        query=q,
        results=[GraphSearchHit(**item) for item in matches],
        total=len(matches),
    )


@router.get("/neighbors/{entity_id}", response_model=GraphEntityNeighborsResponse)
async def get_entity_neighbors(
    entity_id: str,
    scope: str | None = Query(None),
    limit: int = Query(DEFAULT_NEIGHBOR_CAP, ge=1, le=100),
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> GraphEntityNeighborsResponse:
    """Return ACL-filtered 1-hop entity neighbors and relation types (capped at ~25)."""
    filter_criteria = current_user.to_retrieval_filter(scope)
    driver = _get_driver()
    try:
        community_graph = await get_or_compute_communities(filter_criteria, driver=driver)
        result = await fetch_visible_entity_neighbors(
            entity_id,
            filter_criteria,
            community_graph,
            cap=limit,
            driver=driver,
        )
    finally:
        await driver.close()

    if result is None:
        raise HTTPException(status_code=404, detail=f"Entity '{entity_id}' not found.")

    center, neighbors, edges, total_neighbors, truncated = result
    center_node = _member_to_schema(center, group_id=community_graph.entity_to_group.get(center.id))
    neighbor_nodes = [
        _member_to_schema(member, group_id=community_graph.entity_to_group.get(member.id))
        for member in neighbors
    ]
    return GraphEntityNeighborsResponse(
        center_entity_id=entity_id,
        nodes=[center_node, *neighbor_nodes],
        links=[
            GraphLink(
                source=edge.source,
                target=edge.target,
                label=edge.label,
                count=edge.count,
                ingested_at=edge.ingested_at,
            )
            for edge in edges
        ],
        total_neighbors=total_neighbors,
        shown_neighbors=len(neighbors),
        truncated=truncated,
    )


@router.get("/entities/{entity_id}/chunks", response_model=GraphEntityChunksResponse)
async def get_entity_chunks(
    entity_id: str,
    scope: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    current_user: AuthenticatedUser = Depends(get_current_user),
    session=Depends(get_db_session),
) -> GraphEntityChunksResponse:
    """Return chunk texts and related answers for an entity via Postgres mentions and Qdrant payloads.

    Every Qdrant payload and answer record is rechecked against the caller's ACL
    before it is returned, so an entity shared across owners cannot leak another
    owner's content through the graph UI.
    """
    filter_criteria = current_user.to_retrieval_filter(scope)
    rows = (
        (
            await session.execute(
                select(EntityMentionRecord)
                .where(EntityMentionRecord.entity_id == entity_id)
                .order_by(EntityMentionRecord.mention_count.desc(), EntityMentionRecord.id)
                .limit(limit * 4)
            )
        )
        .scalars()
        .all()
    )
    chunk_ids = list(dict.fromkeys(str(row.chunk_id) for row in rows if row.chunk_id))[:limit]

    qdrant = QdrantIndexer()
    try:
        payloads = await qdrant.get_chunks(chunk_ids)
    finally:
        await qdrant.close()

    chunks: list[GraphChunkItem] = []
    permitted_doc_ids: set[str] = set()
    permitted_chunk_ids: set[str] = set()
    for row in rows:
        chunk_id = str(row.chunk_id or "")
        payload = payloads.get(chunk_id)
        if not payload or not filter_criteria.permits_payload(payload):
            continue
        doc_id_val = str(payload.get("doc_id") or row.doc_id or "") or None
        if doc_id_val:
            permitted_doc_ids.add(doc_id_val)
        permitted_chunk_ids.add(chunk_id)
        chunks.append(
            GraphChunkItem(
                chunk_id=chunk_id,
                doc_id=doc_id_val,
                text=str(payload.get("text") or ""),
                source_kind=str(payload.get("source_kind") or row.source_kind or "") or None,
                title=payload.get("title"),
                url=payload.get("url"),
                mention_count=int(row.mention_count or 0),
            )
        )
        if len(chunks) >= limit:
            break

    chat_query_ids = {
        str(row.source_id).removeprefix("chat:query:")
        for row in rows
        if row.source_kind == "chat" and str(row.source_id).startswith("chat:query:")
    }
    chat_answer_ids = {
        str(row.source_id).removeprefix("chat:answer:")
        for row in rows
        if row.source_kind == "chat" and str(row.source_id).startswith("chat:answer:")
    }

    answer_rows = (
        await session.execute(
            select(QueryRecord, AnswerRecord)
            .join(AnswerRecord, AnswerRecord.query_id == QueryRecord.query_id)
            .order_by(AnswerRecord.created_at.desc())
            .limit(100)
        )
    ).all()

    related_answers: list[GraphRelatedAnswer] = []
    seen_answers: set[str] = set()
    for query_rec, ans_rec in answer_rows:
        if ans_rec.answer_id in seen_answers:
            continue
        if not _answer_visible_to_user(ans_rec, query_rec, current_user):
            continue
        cites = list(ans_rec.citations or [])
        matches_citation = any(
            str(c.get("chunk_id") or "") in permitted_chunk_ids
            or str(c.get("doc_id") or "") in permitted_doc_ids
            for c in cites
            if isinstance(c, dict)
        )
        matches_mention = (
            query_rec.query_id in chat_query_ids or ans_rec.answer_id in chat_answer_ids
        )
        if not (matches_mention or matches_citation):
            continue
        seen_answers.add(ans_rec.answer_id)
        related_answers.append(
            GraphRelatedAnswer(
                query_id=query_rec.query_id,
                answer_id=ans_rec.answer_id,
                query=query_rec.raw_query,
                answer=ans_rec.content,
                source=ans_rec.source,
                top_score=float(ans_rec.top_score or 0.0),
                created_at=ans_rec.created_at.isoformat() if ans_rec.created_at else None,
            )
        )
        if len(related_answers) >= 10:
            break

    return GraphEntityChunksResponse(
        entity_id=entity_id,
        chunks=chunks,
        related_answers=related_answers,
    )
