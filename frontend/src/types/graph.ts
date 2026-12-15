export type NodeKind = "group" | "document" | "entity";

export interface TopEntitySummary {
  id: string;
  name: string;
  entity_type: string;
  weighted_degree: number;
}

export interface GraphNode {
  id: string;
  name: string;
  type: string;
  /** group / document / entity */
  node_kind: NodeKind;
  description: string;
  source_kind: string | null;
  source_kinds: string[];
  degree?: number;
  weighted_degree?: number;
  group_id?: string | null;
  size?: number;
  top_entities?: TopEntitySummary[];
  aliases?: string[];
  tier: 1 | 2 | 3;
  ingested_at?: string | null;
  status?: "healthy" | "warning" | "active";
}

export interface GraphLink {
  source: string;
  target: string;
  relation: string;
  tier: 1 | 2 | 3;
  /** Aggregated mention / co-occurrence / inter-group weight. */
  count?: number | null;
  weight?: number | null;
}

export interface GraphGroupSummary {
  group_id: string;
  label: string;
  size: number;
  top_entities: TopEntitySummary[];
  is_unconnected?: boolean;
}

export interface GraphInterGroupEdge {
  source: string;
  target: string;
  weight: number;
}

export interface GraphGroupsData {
  groups: GraphGroupSummary[];
  edges: GraphInterGroupEdge[];
  total_entities: number;
  total_groups: number;
  unconnected_count?: number;
  cached: boolean;
}

export interface GraphGroupDetailData {
  group_id: string;
  label: string;
  size: number;
  nodes: GraphNode[];
  links: GraphLink[];
  total_nodes: number;
  shown_nodes: number;
  truncated: boolean;
}

export interface GraphSearchResult {
  entity_id: string;
  name: string;
  entity_type: string;
  group_id: string;
  group_label: string;
  degree: number;
  weighted_degree: number;
  score: number;
}

export interface GraphNeighborsData {
  center_entity_id: string;
  nodes: GraphNode[];
  links: GraphLink[];
  total_neighbors: number;
  shown_neighbors: number;
  truncated: boolean;
}

export interface GraphChunkText {
  chunk_id: string;
  doc_id: string | null;
  text: string;
  source_kind: string | null;
  title: string | null;
  url: string | null;
  mention_count: number;
}

export interface GraphRelatedAnswer {
  query_id: string;
  answer_id: string;
  query: string;
  answer: string;
  source: string;
  top_score: number;
  created_at: string | null;
}

export interface GraphEntityDetailData {
  entity_id: string;
  chunks: GraphChunkText[];
  related_answers: GraphRelatedAnswer[];
}

export interface GraphQueryDetail {
  query_id: string;
  query: string;
  rewritten_query: string | null;
  answer: string;
  source: string;
  path: string[];
  top_score: number;
  answer_policy: string | null;
  created_at: string | null;
}
