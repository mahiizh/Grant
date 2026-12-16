import { forwardRef, useImperativeHandle } from "react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import type { GraphNode } from "../types/graph";

beforeAll(() => {
  if (typeof globalThis.IntersectionObserver === "undefined") {
    globalThis.IntersectionObserver = class {
      observe() {}
      disconnect() {}
      unobserve() {}
    } as unknown as typeof IntersectionObserver;
  }
  if (typeof globalThis.ResizeObserver === "undefined") {
    globalThis.ResizeObserver = class {
      observe() {}
      disconnect() {}
      unobserve() {}
    } as unknown as typeof ResizeObserver;
  }
});

const { forceSpy, registeredForces, reheatSpy } = vi.hoisted(() => ({
  forceSpy: vi.fn(),
  reheatSpy: vi.fn(),
  registeredForces: new Map<string, unknown>(),
}));

vi.mock("react-force-graph-2d", () => ({
  default: forwardRef(function MockForceGraph(_props: unknown, ref) {
    const chargeForce = { strength: vi.fn() };
    const linkForce = { distance: vi.fn() };
    registeredForces.set("charge", chargeForce);
    registeredForces.set("link", linkForce);

    useImperativeHandle(ref, () => ({
      d3Force: (name: string, fn?: unknown) => {
        forceSpy(name, fn);
        if (fn !== undefined) {
          registeredForces.set(name, fn);
          return undefined;
        }
        return registeredForces.get(name);
      },
      d3ReheatSimulation: reheatSpy,
      zoomToFit: vi.fn(),
      centerAt: vi.fn(),
      zoom: vi.fn(),
      resumeAnimation: vi.fn(),
      pauseAnimation: vi.fn(),
    }));
    return <div data-testid="mock-force-graph" />;
  }),
}));

vi.mock("../context/AppContext", () => ({
  useApp: () => ({ theme: "dark" }),
}));

import { GraphCanvas2D } from "../features/GraphCanvas2D";

describe("GraphCanvas2D group spacing", () => {
  it("registers a collision force that separates overlapping group bubbles", () => {
    const groupNodes: GraphNode[] = [
      {
        id: "grp_1",
        name: "ISO/IEC 27001 · information security controls · ISO",
        type: "group",
        node_kind: "group",
        description: "Group 1",
        source_kind: null,
        source_kinds: [],
        degree: 29,
        size: 29,
        group_id: "grp_1",
        tier: 1,
      },
      {
        id: "grp_2",
        name: "Annex SL · ISO/IEC Directives · Consolidated ISO Supplement",
        type: "group",
        node_kind: "group",
        description: "Group 2",
        source_kind: null,
        source_kinds: [],
        degree: 23,
        size: 23,
        group_id: "grp_2",
        tier: 1,
      },
    ];

    render(
      <GraphCanvas2D
        nodes={groupNodes}
        links={[{ source: "grp_1", target: "grp_2", relation: "INTER_GROUP", tier: 2, weight: 4 }]}
        colorBy="type"
        selectedNodeId={null}
        onSelectNode={() => {}}
        activePath={null}
        highlightedPathNodes={new Set()}
        zoomToTrigger={0}
      />
    );

    const collide = registeredForces.get("collide") as ((alpha: number) => void) & {
      initialize?: (nodes: unknown[]) => void;
    };
    expect(collide).toBeTypeOf("function");
    expect(reheatSpy).toHaveBeenCalled();

    const simNodes = [
      { ...groupNodes[0], x: 0, y: 0 },
      { ...groupNodes[1], x: 5, y: 5 },
    ];
    collide.initialize?.(simNodes);
    for (let tick = 0; tick < 20; tick++) {
      collide(1.0);
    }

    const dx = Math.abs(simNodes[1].x - simNodes[0].x);
    const dy = Math.abs(simNodes[1].y - simNodes[0].y);
    expect(Math.hypot(dx, dy)).toBeGreaterThan(80);
  });
});
