import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import { StageStepper } from "../features/StageStepper";
import { OverviewPage } from "../pages/OverviewPage";

vi.mock("../lib/api/hooks/useMetrics", () => ({
  useOverviewMetrics: () => ({
    data: {
      docs_indexed: 4,
      chunks_indexed: 12,
      entities_indexed: 8,
      relations_indexed: 6,
      p95_latency_ms: null,
      cache_hit_rate: null,
      unverified_facts_pending: 0,
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

describe("Missing metric fallbacks", () => {
  it("renders em-dash instead of placeholder numbers when StageStepper metrics are missing", () => {
    render(
      <StageStepper
        stages={[{ id: "condense", name: "Condense", status: "completed", detail: "done" }]}
      />
    );
    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBe(2);
    expect(screen.queryByText(/618/)).toBeNull();
    expect(screen.queryByText(/0\.0031/)).toBeNull();
  });

  it("omits removed unmeasured Overview tiles and renders em-dash when latency/cache are null", () => {
    render(
      <BrowserRouter>
        <OverviewPage />
      </BrowserRouter>
    );
    expect(screen.queryByText("Golden-Set Accuracy")).toBeNull();
    expect(screen.queryByText("Cost Per Correct Answer")).toBeNull();
    expect(screen.queryByText("Not measured")).toBeNull();
    expect(screen.getAllByText("—").length).toBe(2);
  });
});
