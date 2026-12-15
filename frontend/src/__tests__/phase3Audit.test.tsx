import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppProvider, useApp } from "../context/AppContext";
import { DocumentsPage } from "../pages/DocumentsPage";
import { AskPage } from "../pages/AskPage";

const mockDeleteMutate = vi.fn();

vi.mock("../lib/api/hooks/useDocuments", () => ({
  useDocuments: () => ({
    data: {
      documents: [
        {
          id: "doc_1",
          title: "Architecture Spec.md",
          file_type: "md",
          size_kb: 12,
          chunks: 3,
          entities_extracted: 4,
          relations_extracted: 2,
          tier: 1,
          ingested_at: "2026-12-01",
        },
      ],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useUploadDocument: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteDocument: () => ({ mutate: mockDeleteMutate, isPending: false }),
  useDocumentImpact: () => ({
    data: {
      affected_chunks: ["chk_1"],
      affected_entities: ["Ent1"],
      affected_relations: ["Rel1"],
      blast_radius_score: 0.3,
    },
  }),
  useDocumentStatus: () => ({ data: undefined }),
}));

vi.mock("../lib/api/hooks/useThreads", () => ({
  useThreads: () => ({
    data: [{ thread_id: "th-1", title: "Thread 1", updated_at: "2026-12-15T10:00:00Z" }],
    refetch: vi.fn(),
  }),
  useThread: () => ({
    data: {
      thread_id: "th-1",
      title: "Thread 1",
      shared_scope: null,
      created_at: "2026-12-15T10:00:00Z",
      updated_at: "2026-12-15T10:00:00Z",
      messages: [
        {
          message_id: "msg-1",
          thread_id: "th-1",
          role: "assistant",
          content: "PostgreSQL handles transactional durability [chk_pg_01].",
          raw_query: "Who handles durability?",
          rewritten_query: "Who handles durability?",
          route: "vector",
          cache_status: "miss",
          latency_ms: 42,
          cost_usd: 0.0001,
          tokens: 18,
          trace_id: "tr-1",
          citations: [
            {
              chunk_id: "chk_pg_01",
              doc_id: "doc_pg",
              text: "PostgreSQL ACID durability guarantee.",
              score: 0.91,
              retrieval_method: "hybrid",
            },
          ],
          pipeline_stages: [],
          subgraph_nodes: [],
          source_kind: "docs",
          source: "docs",
          answer_path: ["docs"],
          top_score: 0.91,
          created_at: "2026-12-15T10:00:00Z",
        },
      ],
    },
    refetch: vi.fn(),
  }),
  useCreateThread: () => ({ mutateAsync: vi.fn() }),
  useUpdateThread: () => ({ mutateAsync: vi.fn() }),
  useDeleteThread: () => ({ mutateAsync: vi.fn() }),
  useMessageFeedback: () => ({ mutateAsync: vi.fn() }),
  useAddToGolden: () => ({ mutateAsync: vi.fn() }),
  streamSendMessage: vi.fn(),
}));

afterEach(() => {
  vi.unstubAllGlobals();
  mockDeleteMutate.mockReset();
});

function HealthProbeView() {
  const { storeHealth } = useApp();
  return (
    <div data-testid="health-probe">
      {storeHealth.postgres.status}|{storeHealth.neo4j.status}|{storeHealth.outboxLag.status}
    </div>
  );
}

describe("Phase 3 UI fixes", () => {
  it("parses 503 health response body and maps unhealthy/warning statuses (Item 5)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: false,
        status: 503,
        json: async () => ({
          status: "degraded",
          outbox_lag: 120,
          components: {
            postgres: { status: "healthy", latency_ms: 4.1 },
            qdrant: { status: "healthy", latency_ms: 3.2 },
            neo4j: { status: "unhealthy", latency_ms: 0 },
            redis: { status: "healthy", latency_ms: 1.5 },
            outbox: { status: "warning", latency_ms: 120 },
          },
        }),
      }))
    );

    render(
      <AppProvider>
        <HealthProbeView />
      </AppProvider>
    );

    await waitFor(() => {
      expect(screen.getByTestId("health-probe").textContent).toBe("healthy|down|lagging");
    });
  });

  it("renders interactive citation pills for [chk_...] chunk IDs (Item 4)", () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <BrowserRouter>
          <AppProvider>
            <AskPage />
          </AppProvider>
        </BrowserRouter>
      </QueryClientProvider>
    );

    const pill = screen.getByRole("button", { name: "1" });
    expect(pill).toBeTruthy();
  });

  it("calls deleteDocumentMutation immediately without fake timers and resets on onError (Item 6)", async () => {
    mockDeleteMutate.mockImplementation((_id: string, opts: { onError?: () => void }) => {
      opts.onError?.();
    });
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <BrowserRouter>
          <AppProvider>
            <DocumentsPage />
          </AppProvider>
        </BrowserRouter>
      </QueryClientProvider>
    );

    const delBtn = screen.getByTitle("Delete document");
    fireEvent.click(delBtn);

    const confirmBtn = screen.getByRole("button", { name: "Confirm Cascade Deletion" });
    fireEvent.click(confirmBtn);

    expect(mockDeleteMutate).toHaveBeenCalledTimes(1);
    expect(mockDeleteMutate).toHaveBeenCalledWith("doc_1", expect.any(Object));
    await waitFor(() => {
      expect(screen.queryByText("Executing Multi-Store Cascade Invalidation")).toBeNull();
    });
  });
});
