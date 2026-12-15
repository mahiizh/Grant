import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import type { UseQueryResult } from "@tanstack/react-query";
import type { GraphEntityDetailData, GraphNode } from "../types/graph";

vi.mock("../lib/api/hooks/useGraph", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/api/hooks/useGraph")>();
  return {
    ...actual,
    useEntityDetail: vi.fn(),
  };
});

vi.mock("../features/GraphCanvas2D", () => ({
  GraphCanvas2D: () => <div data-testid="lazy-evidence-canvas" />,
}));

import { NodeInspectorPanel } from "../features/NodeInspectorPanel";
import { EvidenceInspector } from "../features/EvidenceInspector";
import { useEntityDetail } from "../lib/api/hooks/useGraph";

const entityNode: GraphNode = {
  id: "ent-1",
  name: "Aurora Key",
  type: "entity",
  node_kind: "entity",
  description: "Aurora Key",
  source_kind: "document",
  source_kinds: ["document"],
  degree: 2,
  tier: 1,
};

function queryResult<T>(data: T): UseQueryResult<T, Error> {
  return { data, isLoading: false, error: null } as unknown as UseQueryResult<T, Error>;
}

const entityDetailFixture: GraphEntityDetailData = {
  entity_id: "ent-1",
  chunks: [
    {
      chunk_id: "chk-1",
      doc_id: "doc-1",
      text: "Aurora Key protects the Data Platform Team gateway.",
      source_kind: "document",
      title: "Platform runbook",
      url: null,
      mention_count: 3,
    },
  ],
  related_answers: [
    {
      query_id: "q-past-1",
      answer_id: "ans-1",
      query: "How is the gateway secured?",
      answer: "Aurora Key rotates every 24h for gateway access.",
      source: "graph",
      top_score: 0.912,
      created_at: null,
    },
  ],
};

function LocationDisplay() {
  const loc = useLocation();
  return <div data-testid="current-route">{loc.pathname + loc.search}</div>;
}

describe("Graph UI & Evidence Inspector", () => {
  beforeEach(() => {
    vi.mocked(useEntityDetail).mockReturnValue(
      queryResult<GraphEntityDetailData>({ entity_id: "", chunks: [], related_answers: [] })
    );
  });

  it("shows mentioning chunks, related past answers, and Ask about this navigation on Entity click", () => {
    vi.mocked(useEntityDetail).mockReturnValue(queryResult(entityDetailFixture));

    render(
      <MemoryRouter initialEntries={["/graph"]}>
        <NodeInspectorPanel
          node={entityNode}
          nodes={[entityNode]}
          links={[]}
          onSelectNode={() => {}}
        />
        <LocationDisplay />
      </MemoryRouter>
    );

    expect(screen.queryByText("Find path to entity...")).toBeNull();

    fireEvent.mouseDown(screen.getByRole("tab", { name: "Chunks (1)" }), { button: 0 });
    expect(screen.getByText("Aurora Key protects the Data Platform Team gateway.")).toBeTruthy();
    expect(screen.getByText("Platform runbook")).toBeTruthy();

    fireEvent.mouseDown(screen.getByRole("tab", { name: "Answers (1)" }), { button: 0 });
    expect(screen.getByText("How is the gateway secured?")).toBeTruthy();
    expect(screen.getByText("Aurora Key rotates every 24h for gateway access.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Ask about this/i }));
    expect(screen.getByTestId("current-route").textContent).toBe(
      "/ask?q=What%20do%20my%20documents%20say%20about%20Aurora%20Key%3F"
    );
  });

  it("renders lazy-loaded 2D evidence graph and traversed path list below it in EvidenceInspector", async () => {
    const subNodes: GraphNode[] = [
      entityNode,
      { ...entityNode, id: "ent-2", name: "Data Platform Team" },
    ];
    const subLinks = [
      { source: "ent-1", target: "ent-2", relation: "PROTECTS", tier: 1 as const },
    ];

    render(
      <EvidenceInspector
        chunks={[]}
        selectedChunkId={null}
        onSelectChunk={() => {}}
        subgraphNodes={subNodes}
        subgraphLinks={subLinks}
        traversedPath={["ent-1", "ent-2"]}
        onSelectNode={() => {}}
        spans={[]}
      />
    );

    fireEvent.mouseDown(screen.getByRole("tab", { name: /Evidence Graph/i }), { button: 0 });
    expect(await screen.findByTestId("lazy-evidence-canvas")).toBeTruthy();
    expect(screen.getByText("Traversed Path")).toBeTruthy();
    expect(screen.getByText("ent-1")).toBeTruthy();
    expect(screen.getByText("ent-2")).toBeTruthy();
  });
});
