import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const { useGraphMock } = vi.hoisted(() => ({ useGraphMock: vi.fn() }));

vi.mock("../lib/api/hooks/useGraph", () => ({ useGraph: useGraphMock }));
vi.mock("../features/GraphCanvas2D", () => ({
  GraphCanvas2D: () => <div data-testid="graph-canvas-2d" />,
}));
vi.mock("../features/GraphCanvas3D", () => ({
  default: () => <div data-testid="graph-canvas-3d" />,
}));
vi.mock("../features/GraphMinimap", () => ({
  GraphMinimap: () => <div data-testid="graph-minimap" />,
}));
vi.mock("../features/NodeInspectorPanel", () => ({ NodeInspectorPanel: () => null }));
vi.mock("../features/EntityTable", () => ({ EntityTable: () => null }));
vi.mock("sonner", () => ({ toast: { info: vi.fn() } }));

import { GraphPage } from "../pages/GraphPage";

function renderGraphPage() {
  return render(
    <MemoryRouter>
      <GraphPage />
    </MemoryRouter>
  );
}

describe("GraphPage controls", () => {
  beforeEach(() => {
    useGraphMock.mockReturnValue({
      data: {
        nodes: [],
        links: [],
        total_nodes: 5,
        total_links: 8,
        shown_nodes: 1,
        shown_links: 2,
        truncated: true,
        showing: "Showing 1 of 5 nodes · 2 of 8 edges",
      },
    });
  });

  it("defaults and resets minimum co-occurrence to 2", () => {
    renderGraphPage();
    const select = screen.getByLabelText(
      "Filter graph edges by minimum co-occurrence count"
    ) as HTMLSelectElement;

    expect(select.value).toBe("2");

    fireEvent.change(select, { target: { value: "10" } });
    expect(select.value).toBe("10");

    fireEvent.click(screen.getByRole("button", { name: /reset/i }));
    expect(select.value).toBe("2");
  });

  it("shows truncation metadata and omits retired legend types", () => {
    renderGraphPage();

    expect(screen.getByText("Showing 1 of 5 nodes · 2 of 8 edges")).toBeTruthy();
    expect(screen.getByText("Documents [D]")).toBeTruthy();
    expect(screen.getByText("Entities [E]")).toBeTruthy();
    expect(screen.getByText("Queries [Q]")).toBeTruthy();
    expect(screen.queryByText("Mechanisms [M]")).toBeNull();
    expect(screen.queryByText("Services [S]")).toBeNull();
  });
});
