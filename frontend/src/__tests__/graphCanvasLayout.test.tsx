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

const {
  forceSpy,
  registeredForces,
  reheatSpy,
  zoomToFitSpy,
  centerAtSpy,
  zoomSpy,
  fgPropsCapture,
} = vi.hoisted(() => ({
  forceSpy: vi.fn(),
  reheatSpy: vi.fn(),
  zoomToFitSpy: vi.fn(),
  centerAtSpy: vi.fn(),
  zoomSpy: vi.fn((k?: number) => (k === undefined ? 1 : undefined)),
  registeredForces: new Map<string, unknown>(),
  fgPropsCapture: { current: null as Record<string, any> | null },
}));

vi.mock("react-force-graph-2d", () => ({
  default: forwardRef(function MockForceGraph(props: Record<string, any>, ref) {
    fgPropsCapture.current = props;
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
      zoomToFit: zoomToFitSpy,
      centerAt: centerAtSpy,
      zoom: zoomSpy,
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

  it("paints label hitboxes for groups, seeds expanded members in place, and frames focusGroupId", () => {
    const onSelectNode = vi.fn();
    const groupNodes: GraphNode[] = [
      {
        id: "grp_1",
        name: "ISO/IEC 27001 · information security controls · ISO",
        type: "group",
        node_kind: "group",
        description: "Group 1",
        source_kind: null,
        source_kinds: [],
        degree: 10,
        size: 10,
        group_id: "grp_1",
        tier: 1,
      },
    ];

    const { rerender } = render(
      <GraphCanvas2D
        nodes={groupNodes}
        links={[]}
        colorBy="type"
        selectedNodeId={null}
        onSelectNode={onSelectNode}
        activePath={null}
        highlightedPathNodes={new Set()}
        zoomToTrigger={0}
      />
    );

    const mockCtx = {
      fillStyle: "",
      font: "",
      beginPath: vi.fn(),
      arc: vi.fn(),
      fill: vi.fn(),
      fillRect: vi.fn(),
      measureText: vi.fn(() => ({ width: 120 })),
    };

    // Label hitbox should be painted alongside bubble circle
    fgPropsCapture.current?.nodePointerAreaPaint(
      { ...groupNodes[0], x: 240, y: 120 },
      "#ff0000",
      mockCtx,
      1
    );
    expect(mockCtx.arc).toHaveBeenCalled();
    expect(mockCtx.fillRect).toHaveBeenCalled();

    // Clicking a positioned group caches its coordinates and expands in place
    fgPropsCapture.current?.onNodeClick({ ...groupNodes[0], x: 240, y: 120 });
    expect(onSelectNode).toHaveBeenCalledTimes(1);

    const expandedMembers: GraphNode[] = [
      {
        id: "ent_a",
        name: "ISO 27001",
        type: "standard",
        node_kind: "entity",
        description: "ISO 27001",
        source_kind: "document",
        source_kinds: ["document"],
        degree: 3,
        group_id: "grp_1",
        tier: 1,
      },
      {
        id: "ent_b",
        name: "Annex A",
        type: "standard",
        node_kind: "entity",
        description: "Annex A",
        source_kind: "document",
        source_kinds: ["document"],
        degree: 2,
        group_id: "grp_1",
        tier: 1,
      },
      {
        id: "ent_c",
        name: "Risk Assessment",
        type: "process",
        node_kind: "entity",
        description: "Risk Assessment",
        source_kind: "document",
        source_kinds: ["document"],
        degree: 2,
        group_id: "grp_1",
        tier: 1,
      },
    ];

    zoomToFitSpy.mockClear();
    rerender(
      <GraphCanvas2D
        nodes={expandedMembers}
        links={[]}
        colorBy="type"
        selectedNodeId={null}
        onSelectNode={onSelectNode}
        activePath={null}
        highlightedPathNodes={new Set()}
        zoomToTrigger={0}
        focusGroupId="grp_1"
      />
    );

    const seededNodes = fgPropsCapture.current?.graphData.nodes as Array<{ x?: number; y?: number }>;
    expect(seededNodes).toHaveLength(3);
    for (const member of seededNodes) {
      expect(typeof member.x).toBe("number");
      expect(typeof member.y).toBe("number");
      expect(Math.hypot((member.x ?? 0) - 240, (member.y ?? 0) - 120)).toBeLessThan(80);
    }

    fgPropsCapture.current?.onEngineStop();
    expect(zoomToFitSpy).toHaveBeenCalledWith(expect.any(Number), 96, expect.any(Function));
  });

  it("configures bounded warmup/cooldown ticks, redraws hover via ref without recreating callbacks, and pans on panRequest", () => {
    zoomSpy.mockClear();
    centerAtSpy.mockClear();

    const groupNodes: GraphNode[] = [
      {
        id: "grp_1",
        name: "ISO 27001 · Annex A",
        type: "group",
        node_kind: "group",
        description: "Group",
        source_kind: "document",
        source_kinds: ["document"],
        degree: 0,
        size: 10,
        tier: 1,
      },
    ];

    const { rerender } = render(
      <GraphCanvas2D
        nodes={groupNodes}
        links={[]}
        colorBy="type"
        selectedNodeId={null}
        onSelectNode={vi.fn()}
        activePath={null}
        highlightedPathNodes={new Set()}
        zoomToTrigger={0}
      />
    );

    expect(fgPropsCapture.current?.warmupTicks).toBe(70);
    expect(fgPropsCapture.current?.cooldownTicks).toBe(80);

    const initialPainter = fgPropsCapture.current?.nodeCanvasObject;
    fgPropsCapture.current?.onNodeHover(groupNodes[0]);
    expect(zoomSpy).toHaveBeenCalledWith(1);
    expect(fgPropsCapture.current?.nodeCanvasObject).toBe(initialPainter);

    rerender(
      <GraphCanvas2D
        nodes={groupNodes}
        links={[]}
        colorBy="type"
        selectedNodeId={null}
        onSelectNode={vi.fn()}
        activePath={null}
        highlightedPathNodes={new Set()}
        zoomToTrigger={0}
        panRequest={{ x: 120, y: -45, seq: 1 }}
      />
    );

    expect(centerAtSpy).toHaveBeenCalledWith(120, -45, 350);
  });
});
