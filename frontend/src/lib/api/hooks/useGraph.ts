import { useQuery } from "@tanstack/react-query";
import { apiClient, formatApiError } from "../client";
import type {
  GraphEntityDetailData,
  GraphGroupDetailData,
  GraphGroupsData,
  GraphNeighborsData,
  GraphNode,
  GraphSearchResult,
} from "../../../types/graph";

function mapMemberNode(node: {
  id: string;
  name: string;
  type: string;
  node_kind?: string;
  group_id?: string | null;
  aliases?: string[];
  ingested_at?: string | null;
  degree?: number;
  weighted_degree?: number;
  source_kind?: string | null;
  source_kinds?: string[];
  description?: string | null;
}): GraphNode {
  return {
    id: node.id,
    name: node.name,
    type: node.type,
    node_kind: node.node_kind === "document" ? "document" : "entity",
    description: node.description ?? node.name,
    source_kind: node.source_kind ?? null,
    source_kinds: node.source_kinds ?? [],
    degree: node.degree ?? 0,
    weighted_degree: node.weighted_degree ?? 0,
    group_id: node.group_id ?? null,
    aliases: node.aliases ?? [],
    tier: 1,
    ingested_at: node.ingested_at ?? null,
  };
}

/** Top-level ACL-filtered Louvain entity communities + inter-group edges. */
export function useGraphGroups() {
  return useQuery({
    queryKey: ["graph-groups"],
    queryFn: async (): Promise<GraphGroupsData> => {
      const { data, error } = await apiClient.GET("/graph/groups");
      if (error || !data) throw new Error(formatApiError(error, "Failed to fetch graph groups"));
      return {
        groups: data.groups.map((g) => ({
          group_id: g.group_id,
          label: g.label,
          size: g.size,
          top_entities: g.top_entities ?? [],
          is_unconnected: g.is_unconnected ?? false,
        })),
        edges: data.edges,
        total_entities: data.total_entities ?? 0,
        total_groups: data.total_groups ?? data.groups.length,
        unconnected_count: data.unconnected_count ?? 0,
        cached: data.cached ?? false,
      };
    },
  });
}

/** Fetch member entities and intra-group edges for one community using the typed client. */
export async function fetchGraphGroupDetail(
  groupId: string,
  limit = 150
): Promise<GraphGroupDetailData> {
  const { data, error } = await apiClient.GET("/graph/groups/{group_id}", {
    params: {
      path: { group_id: groupId },
      query: { limit },
    },
  });
  if (error || !data) {
    throw new Error(formatApiError(error, "Failed to fetch group members"));
  }
  return {
    group_id: data.group_id,
    label: data.label,
    size: data.size,
    nodes: data.nodes.map(mapMemberNode),
    links: data.links.map((l) => ({
      source: l.source,
      target: l.target,
      relation: l.label ?? "RELATES_TO",
      tier: l.tier === 2 || l.tier === 3 ? l.tier : 1,
      count: l.count ?? null,
    })),
    total_nodes: data.total_nodes,
    shown_nodes: data.shown_nodes,
    truncated: data.truncated ?? false,
  };
}

/** Expand a single community into its visible member entities and intra-group edges. */
export function useGraphGroupDetail(groupId: string | null, limit = 150) {
  return useQuery({
    queryKey: ["graph-group-detail", groupId, limit],
    queryFn: async (): Promise<GraphGroupDetailData | null> => {
      if (!groupId) return null;
      return fetchGraphGroupDetail(groupId, limit);
    },
    enabled: Boolean(groupId),
  });
}

/** Search visible entities with their group_id for quick drill-down. */
export function useGraphSearch(queryText: string, limit = 20) {
  const trimmed = queryText.trim();
  return useQuery({
    queryKey: ["graph-search", trimmed, limit],
    queryFn: async (): Promise<GraphSearchResult[]> => {
      if (!trimmed) return [];
      const { data, error } = await apiClient.GET("/graph/search", {
        params: { query: { q: trimmed, limit } },
      });
      if (error || !data) throw new Error(formatApiError(error, "Failed to search entities"));
      return data.results.map((hit) => ({
        entity_id: hit.entity_id,
        name: hit.name,
        entity_type: hit.entity_type,
        group_id: hit.group_id,
        group_label: hit.group_label,
        degree: hit.degree ?? 0,
        weighted_degree: hit.weighted_degree ?? 0,
        score: hit.score ?? 1.0,
      }));
    },
    enabled: trimmed.length > 0,
  });
}

/** Fetch 1-hop ACL-visible neighbors (capped) for an entity. */
export function useEntityNeighbors(entityId: string | null, limit = 25) {
  return useQuery({
    queryKey: ["graph-entity-neighbors", entityId, limit],
    queryFn: async (): Promise<GraphNeighborsData | null> => {
      if (!entityId) return null;
      const { data, error } = await apiClient.GET("/graph/neighbors/{entity_id}", {
        params: {
          path: { entity_id: entityId },
          query: { limit },
        },
      });
      if (error || !data) {
        throw new Error(formatApiError(error, "Failed to fetch entity neighbors"));
      }
      return {
        center_entity_id: data.center_entity_id,
        nodes: data.nodes.map(mapMemberNode),
        links: data.links.map((l) => ({
          source: l.source,
          target: l.target,
          relation: l.label ?? "RELATES_TO",
          tier: l.tier === 2 || l.tier === 3 ? l.tier : 1,
          count: l.count ?? null,
        })),
        total_neighbors: data.total_neighbors ?? 0,
        shown_neighbors: data.shown_neighbors ?? 0,
        truncated: data.truncated ?? false,
      };
    },
    enabled: Boolean(entityId),
  });
}

/** Entity click: ACL-checked Qdrant chunk payloads + related past answers from Postgres. */
export function useEntityDetail(entityId: string | null) {
  return useQuery({
    queryKey: ["graph-entity-detail", entityId],
    queryFn: async (): Promise<GraphEntityDetailData> => {
      if (!entityId) return { entity_id: "", chunks: [], related_answers: [] };
      const { data, error } = await apiClient.GET("/graph/entities/{entity_id}/chunks", {
        params: { path: { entity_id: entityId } },
      });
      if (error || !data) throw new Error(formatApiError(error, "Failed to fetch entity detail"));
      return {
        entity_id: data.entity_id,
        chunks: data.chunks.map((c) => ({
          chunk_id: c.chunk_id,
          doc_id: c.doc_id ?? null,
          text: c.text,
          source_kind: c.source_kind ?? null,
          title: c.title ?? null,
          url: c.url ?? null,
          mention_count: c.mention_count ?? 0,
        })),
        related_answers: (data.related_answers ?? []).map((a) => ({
          query_id: a.query_id,
          answer_id: a.answer_id,
          query: a.query,
          answer: a.answer,
          source: a.source,
          top_score: a.top_score ?? 0,
          created_at: a.created_at ?? null,
        })),
      };
    },
    enabled: Boolean(entityId),
  });
}
