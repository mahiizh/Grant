import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { GraphLink, GraphNode } from "../types/graph";

const {
  useGraphGroupsMock,
  useGraphSearchMock,
  useEntityNeighborsMock,
  fetchGraphGroupDetailMock,
  canvasPropsCapture,
} = vi.hoisted(() => ({
  useGraphGroupsMock: vi.fn(),
  useGraphSearchMock: vi.fn(),
  useEntityNeighborsMock: vi.fn(),
  fetchGraphGroupDetailMock: vi.fn(),
  canvasPropsCapture: {
    latest: null as {
      nodes: GraphNode[];
      links: GraphLink[];
      selectedNodeId: string | null;
      onSelectNode: (node: GraphNode) => void;
    } | null,
  },
}));

vi.mock("../lib/api/hooks/useGraph", () => ({
  useGraphGroups: useGraphGroupsMock,
  useGraphSearch: useGraphSearchMock,
  useEntityNeighbors: useEntityNeighborsMock,
  fetchGraphGroupDetail: fetchGraphGroupDetailMock,
  useEntityDetail: vi.fn(() => ({ data: { entity_id: "", chunks: [], related_answers: [] }, isLoading: false, error: null })),
}));

vi.mock("../features/GraphCanvas2D", () => ({
  GraphCanvas2D: (props: {
    nodes: GraphNode[];
    links: GraphLink[];
    selectedNodeId: string | null;
    onSelectNode: (node: GraphNode) => void;
  }) => {
    canvasPropsCapture.latest = props;
    return (
      <div data-testid="graph-canvas-2d">
        {props.nodes.map((node) => (
          <button
            key={node.id}
            type="button"
            data-testid={`canvas-node-${node.id}`}
            onClick={() => props.onSelectNode(node)}
          >
            {node.name}
          </button>
        ))}
      </div>
    );
  },
}));

vi.mock("../features/GraphMinimap", () => ({
  GraphMinimap: () => <div data-testid="graph-minimap" />,
}));
vi.mock("../features/NodeInspectorPanel", () => ({
  NodeInspectorPanel: ({ node }: { node: GraphNode | null }) =>
    node ? <div data-testid="node-inspector">{node.name}</div> : null,
}));
vi.mock("sonner", () => ({ toast: { info: vi.fn(), error: vi.fn() } }));

import { GraphPage } from "../pages/GraphPage";

function renderGraphPage() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <GraphPage />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("GraphPage 2D grouped explorer", () => {
  beforeEach(() => {
    canvasPropsCapture.latest = null;
    fetchGraphGroupDetailMock.mockReset();

    useGraphGroupsMock.mockReturnValue({
      data: {
        groups: [
          {
            group_id: "grp-1",
            label: "Postgres, PgBouncer",
            size: 3,
            top_entities: [],
            is_unconnected: false,
          },
          {
            group_id: "grp-2",
            label: "Qdrant, Vector",
            size: 2,
            top_entities: [],
            is_unconnected: false,
          },
          {
            group_id: "grp_unconnected",
            label: "Unconnected",
            size: 3,
            top_entities: [],
            is_unconnected: true,
          },
        ],
        edges: [{ source: "grp-1", target: "grp-2", weight: 4 }],
        total_entities: 8,
        total_groups: 3,
        unconnected_count: 3,
        cached: false,
      },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });

    useGraphSearchMock.mockImplementation((q: string) => ({
      data: q.trim()
        ? [
            {
              entity_id: "ent-pg",
              name: "Postgres",
              entity_type: "database",
              group_id: "grp-1",
              group_label: "Postgres, PgBouncer",
              degree: 4,
              weighted_degree: 7,
              score: 0.95,
            },
          ]
        : [],
      isFetching: false,
    }));

    useEntityNeighborsMock.mockImplementation((entityId: string | null) => ({
      data: entityId
        ? {
            center_entity_id: entityId,
            nodes: [
              {
                id: "ent-redis",
                name: "Redis",
                type: "database",
                node_kind: "entity",
                description: "Redis",
                source_kind: null,
                source_kinds: [],
                degree: 2,
                group_id: "grp-2",
                tier: 1,
              },
            ],
            links: [
              {
                source: entityId,
                target: "ent-redis",
                relation: "CACHES_FOR",
                tier: 1,
              },
            ],
            total_neighbors: 1,
            shown_neighbors: 1,
            truncated: false,
          }
        : null,
    }));

    fetchGraphGroupDetailMock.mockResolvedValue({
      group_id: "grp-1",
      label: "Postgres, PgBouncer",
      size: 160,
      nodes: [
        {
          id: "ent-pg",
          name: "Postgres",
          type: "database",
          node_kind: "entity",
          description: "Postgres primary DB",
          source_kind: "document",
          source_kinds: ["document"],
          degree: 4,
          group_id: "grp-1",
          tier: 1,
        },
        {
          id: "ent-pb",
          name: "PgBouncer",
          type: "service",
          node_kind: "entity",
          description: "Connection pooler",
          source_kind: "document",
          source_kinds: ["document"],
          degree: 3,
          group_id: "grp-1",
          tier: 1,
        },
      ],
      links: [
        {
          source: "ent-pg",
          target: "ent-pb",
          relation: "CO_OCCURS",
          tier: 1,
          count: 5,
        },
      ],
      total_nodes: 160,
      shown_nodes: 2,
      truncated: true,
    });
  });

  it("renders topic group bubbles first, hides Unconnected by default, and omits removed controls", () => {
    renderGraphPage();

    expect(screen.getByTestId("canvas-node-grp-1")).toBeTruthy();
    expect(screen.getByTestId("canvas-node-grp-2")).toBeTruthy();
    expect(screen.queryByTestId("canvas-node-grp_unconnected")).toBeNull();
    expect(screen.getByText("2 groups · 8 entities")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Unconnected (3)" })).toBeTruthy();
    expect(screen.getByText("Topic Groups [G]")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /3D/i })).toBeNull();
    expect(
      screen.queryByLabelText("Filter graph edges by minimum co-occurrence count")
    ).toBeNull();
  });

  it("toggles visibility of the Unconnected singletons group", () => {
    renderGraphPage();

    const toggle = screen.getByRole("button", { name: "Unconnected (3)" });
    expect(screen.queryByTestId("canvas-node-grp_unconnected")).toBeNull();

    fireEvent.click(toggle);
    expect(screen.getByTestId("canvas-node-grp_unconnected")).toBeTruthy();
    expect(screen.getByText("3 groups · 8 entities")).toBeTruthy();

    fireEvent.click(toggle);
    expect(screen.queryByTestId("canvas-node-grp_unconnected")).toBeNull();
  });

  it("expands a clicked group in place while keeping others collapsed, and collapses back", async () => {
    renderGraphPage();

    fireEvent.click(screen.getByTestId("canvas-node-grp-1"));

    await waitFor(() => {
      expect(screen.getByTestId("canvas-node-ent-pg")).toBeTruthy();
      expect(screen.getByTestId("canvas-node-ent-pb")).toBeTruthy();
    });

    // Other group stays collapsed; truncation notice appears
    expect(screen.getByTestId("canvas-node-grp-2")).toBeTruthy();
    expect(screen.queryByTestId("canvas-node-grp-1")).toBeNull();
    expect(
      screen.getByText('Group "Postgres, PgBouncer" showing 2 of 160 entities')
    ).toBeTruthy();

    // Collapse back restores grp-1 bubble
    fireEvent.click(screen.getByRole("button", { name: /Collapse \(1\)/i }));
    expect(screen.getByTestId("canvas-node-grp-1")).toBeTruthy();
    expect(screen.queryByTestId("canvas-node-ent-pg")).toBeNull();
  });

  it("search selection expands the entity's group, centers it, and shows 1-hop neighbors", async () => {
    renderGraphPage();

    const input = screen.getByLabelText("Search entities");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Postgres" } });

    const hitBtn = await screen.findByText("database · Postgres, PgBouncer");
    fireEvent.click(hitBtn);

    await waitFor(() => {
      expect(canvasPropsCapture.latest?.selectedNodeId).toBe("ent-pg");
      expect(screen.getByTestId("canvas-node-ent-redis")).toBeTruthy();
      expect(screen.getByTestId("node-inspector")).toBeTruthy();
    });
  });

  it("filters dense intra-group edges to focused mode (>60 links) and toggles all edges", async () => {
    const members = Array.from({ length: 15 }, (_, idx) => ({
      id: `ent-${idx}`,
      name: `Entity ${idx}`,
      type: "entity",
      node_kind: "entity" as const,
      description: `Entity ${idx}`,
      source_kind: "document" as const,
      source_kinds: ["document"],
      degree: 10,
      weighted_degree: 20 - idx,
      group_id: "grp-dense",
      tier: 1 as const,
    }));
    const denseLinks: Array<{ source: string; target: string; relation: string; weight: number }> = [];
    for (let i = 0; i < 15 && denseLinks.length < 90; i++) {
      for (let j = i + 1; j < 15 && denseLinks.length < 90; j++) {
        denseLinks.push({
          source: `ent-${i}`,
          target: `ent-${j}`,
          relation: "CO_OCCURS",
          weight: denseLinks.length < 5 ? 3 : 1,
        });
      }
    }

    useGraphGroupsMock.mockReturnValue({
      data: {
        groups: [
          {
            group_id: "grp-dense",
            label: "Dense Cluster",
            size: 15,
            top_entities: ["Entity 0"],
            member_ids: members.map((m) => m.id),
          },
        ],
        edges: [],
        total_entities: 15,
        total_groups: 1,
        unconnected_count: 0,
        cached: true,
      },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    fetchGraphGroupDetailMock.mockResolvedValue({
      group_id: "grp-dense",
      label: "Dense Cluster",
      size: 15,
      shown_nodes: 15,
      truncated: false,
      nodes: members,
      links: denseLinks,
    });

    renderGraphPage();
    fireEvent.click(screen.getByTestId("canvas-node-grp-dense"));

    const toggleBtn = await screen.findByRole("button", { name: /Edges: Focused \(80\/90\)/i });
    expect(toggleBtn).toBeTruthy();
    expect(canvasPropsCapture.latest?.links).toHaveLength(80);

    fireEvent.click(toggleBtn);
    expect(screen.getByRole("button", { name: /Edges: All \(90\)/i })).toBeTruthy();
    expect(canvasPropsCapture.latest?.links).toHaveLength(90);
  });

  it("renders empty state when no groups/documents exist yet", () => {
    useGraphGroupsMock.mockReturnValue({
      data: { groups: [], edges: [], total_entities: 0, total_groups: 0, unconnected_count: 0, cached: false },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    renderGraphPage();
    expect(screen.getByText("No documents indexed yet")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Go to Documents/i })).toBeTruthy();
  });
});
