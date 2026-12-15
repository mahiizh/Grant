from pydantic import BaseModel, Field


class GraphLink(BaseModel):
    source: str
    target: str
    label: str = "RELATES_TO"
    tier: int | None = None
    # Aggregated mention/co-occurrence count when the edge carries one.
    count: int | None = None
    ingested_at: str | None = None


class GraphChunkItem(BaseModel):
    """One chunk text from Qdrant for a Postgres entity mention."""

    chunk_id: str
    doc_id: str | None = None
    text: str
    source_kind: str | None = None
    title: str | None = None
    url: str | None = None
    mention_count: int = 0


class GraphRelatedAnswer(BaseModel):
    """One ACL-permitted past answer referencing an entity."""

    query_id: str
    answer_id: str
    query: str
    answer: str
    source: str
    top_score: float = 0.0
    created_at: str | None = None


class GraphEntityChunksResponse(BaseModel):
    entity_id: str
    chunks: list[GraphChunkItem]
    related_answers: list[GraphRelatedAnswer] = Field(default_factory=list)


class GraphGroupEntitySummary(BaseModel):
    id: str
    name: str
    entity_type: str
    weighted_degree: int = 0


class GraphGroupSummary(BaseModel):
    group_id: str
    label: str
    size: int
    top_entities: list[GraphGroupEntitySummary] = Field(default_factory=list)
    is_unconnected: bool = False


class GraphInterGroupEdge(BaseModel):
    source: str
    target: str
    weight: int


class GraphGroupsResponse(BaseModel):
    groups: list[GraphGroupSummary]
    edges: list[GraphInterGroupEdge]
    total_entities: int = 0
    total_groups: int = 0
    unconnected_count: int = 0
    cached: bool = False


class GraphGroupMemberNode(BaseModel):
    id: str
    name: str
    type: str
    node_kind: str = "entity"
    group_id: str | None = None
    aliases: list[str] = Field(default_factory=list)
    ingested_at: str | None = None
    degree: int = 0
    weighted_degree: int = 0
    source_kind: str | None = None
    source_kinds: list[str] = Field(default_factory=list)
    description: str | None = None


class GraphGroupDetailResponse(BaseModel):
    group_id: str
    label: str
    size: int
    nodes: list[GraphGroupMemberNode]
    links: list[GraphLink]
    total_nodes: int
    shown_nodes: int
    truncated: bool = False


class GraphSearchHit(BaseModel):
    entity_id: str
    name: str
    entity_type: str
    group_id: str
    group_label: str
    degree: int = 0
    weighted_degree: int = 0
    score: float = 1.0


class GraphSearchResponse(BaseModel):
    query: str
    results: list[GraphSearchHit]
    total: int = 0


class GraphEntityNeighborsResponse(BaseModel):
    center_entity_id: str
    nodes: list[GraphGroupMemberNode]
    links: list[GraphLink]
    total_neighbors: int = 0
    shown_neighbors: int = 0
    truncated: bool = False
