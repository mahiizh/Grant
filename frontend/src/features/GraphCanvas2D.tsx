import { useRef, useEffect, useState, useMemo, useCallback } from "react";
import ForceGraph2D, { ForceGraphMethods } from "react-force-graph-2d";
import { GraphLink, GraphNode } from "../types/graph";
import { NodeContextMenu } from "./NodeContextMenu";
import { useApp } from "../context/AppContext";
import { toast } from "sonner";

export interface GraphCanvas2DProps {
  nodes: GraphNode[];
  links: GraphLink[];
  colorBy: "type" | "tier";
  selectedNodeId: string | null;
  onSelectNode: (node: GraphNode) => void;
  onExpandNeighbors?: (node: GraphNode) => void;
  activePath: string[] | null;
  highlightedPathNodes: Set<string>;
  zoomToTrigger: number;
  /** Group ID to frame cleanly once a collapsed community expands in place. */
  focusGroupId?: string | null;
  /** External pan target triggered from GraphMinimap. */
  panRequest?: { x: number; y: number; seq: number } | null;
  /** Live world-space viewport bounds for GraphMinimap indicator. */
  onViewportChange?: (viewport: {
    centerX: number;
    centerY: number;
    widthWorld: number;
    heightWorld: number;
  }) => void;
  /** Always render relation labels on edges (e.g. Answer Evidence Inspector). Hovering an edge always reveals its relation label. */
  showEdgeLabels?: boolean;
}

const TYPE_COLORS: Record<string, string> = {
  group: "#6366F1",
  mechanism: "#F59E0B",
  database: "#38BDF8",
  person: "#8B5CF6",
  team: "#8B5CF6",
  service: "#10B981",
  document: "#38BDF8",
  query: "#F472B6",
  entity: "#8B5CF6",
};

const TIER_COLORS: Record<number, string> = {
  1: "#38BDF8",
  2: "#10B981",
  3: "#F59E0B",
};

const GLYPH_MAP: Record<string, string> = {
  group: "G",
  mechanism: "M",
  database: "D",
  person: "P",
  team: "T",
  service: "S",
  document: "D",
  query: "Q",
  entity: "E",
};

function getNodeRadius(node: GraphNode & { val?: number }): number {
  if (node.node_kind === "group") {
    return Math.max(13, Math.min(34, 10 + Math.sqrt(node.size || 1) * 4));
  }
  if (typeof node.val === "number" && node.val > 0) return node.val;
  const deg = node.weighted_degree ?? node.degree ?? 1;
  return Math.max(5, Math.min(13, 5 + Math.sqrt(deg) * 1.4));
}

export function GraphCanvas2D({
  nodes,
  links,
  colorBy,
  selectedNodeId,
  onSelectNode,
  onExpandNeighbors,
  activePath,
  highlightedPathNodes,
  zoomToTrigger,
  focusGroupId = null,
  panRequest = null,
  onViewportChange,
  showEdgeLabels = false,
}: GraphCanvas2DProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const fgRef = useRef<ForceGraphMethods | undefined>(undefined);
  const lastNodePosRef = useRef<Map<string, { x: number; y: number }>>(new Map());
  const lastGroupPosRef = useRef<Map<string, { x: number; y: number }>>(new Map());
  const hoverNodeRef = useRef<GraphNode | null>(null);
  const hoverLinkRef = useRef<GraphLink | null>(null);
  const hoverNeighborsRef = useRef<Set<string>>(new Set());
  const labelWidthCacheRef = useRef<Map<string, number>>(new Map());
  const { theme } = useApp();
  const [dimensions, setDimensions] = useState({ width: 800, height: 500 });
  const [hiddenNodeIds, setHiddenNodeIds] = useState<Set<string>>(new Set());
  const [contextMenu, setContextMenu] = useState<{
    node: GraphNode;
    position: { x: number; y: number };
  } | null>(null);

  const isLightCanvas = theme === "light";
  const canvasBg = isLightCanvas ? "#f8fafc" : "#09090b";

  const visibleNodes = useMemo(() => {
    if (hiddenNodeIds.size === 0) return nodes;
    return nodes.filter((n) => !hiddenNodeIds.has(n.id));
  }, [nodes, hiddenNodeIds]);

  const visibleLinks = useMemo(() => {
    if (hiddenNodeIds.size === 0) return links;
    return links.filter((l) => {
      const s = typeof l.source === "object" ? (l.source as GraphNode).id : l.source;
      const t = typeof l.target === "object" ? (l.target as GraphNode).id : l.target;
      return !hiddenNodeIds.has(s) && !hiddenNodeIds.has(t);
    });
  }, [links, hiddenNodeIds]);

  const hydratedNodes = useMemo(() => {
    const newByGroup = new Map<string, number>();
    return visibleNodes.map((n) => {
      const existing = lastNodePosRef.current.get(n.id);
      if (existing) {
        return { ...n, x: existing.x, y: existing.y };
      }
      if (n.node_kind !== "group" && n.group_id) {
        const anchor = lastGroupPosRef.current.get(n.group_id);
        if (anchor) {
          const idx = newByGroup.get(n.group_id) ?? 0;
          newByGroup.set(n.group_id, idx + 1);
          const angle = idx * 2.399963; // golden-angle spiral so expanded entities open cleanly in place
          const ringRadius = 18 + Math.sqrt(idx + 1) * 18;
          return {
            ...n,
            x: anchor.x + Math.cos(angle) * ringRadius,
            y: anchor.y + Math.sin(angle) * ringRadius,
          };
        }
      }
      return { ...n };
    });
  }, [visibleNodes]);

  const stableGraphData = useMemo(
    () => ({
      nodes: hydratedNodes,
      links: visibleLinks.map((l) => ({ ...l })),
    }),
    [hydratedNodes, visibleLinks]
  );

  const prefersReducedMotion = useMemo(
    () => window.matchMedia("(prefers-reduced-motion: reduce)").matches,
    []
  );

  useEffect(() => {
    if (!containerRef.current) return;
    const updateSize = () => {
      if (containerRef.current) {
        setDimensions({
          width: containerRef.current.clientWidth,
          height: containerRef.current.clientHeight,
        });
      }
    };

    updateSize();
    const observer = new ResizeObserver(updateSize);
    observer.observe(containerRef.current);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!containerRef.current) return;

    const observer = new IntersectionObserver(([entry]) => {
      if (fgRef.current) {
        if (entry.isIntersecting) {
          fgRef.current.resumeAnimation();
        } else {
          fgRef.current.pauseAnimation();
        }
      }
    });

    observer.observe(containerRef.current);

    const handleVisibility = () => {
      if (!fgRef.current) return;
      if (document.hidden) {
        fgRef.current.pauseAnimation();
      } else {
        fgRef.current.resumeAnimation();
      }
    };
    document.addEventListener("visibilitychange", handleVisibility);

    return () => {
      observer.disconnect();
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, []);

  const activePathLinkKeys = useMemo(() => {
    const keys = new Set<string>();
    if (!activePath || activePath.length < 2) return keys;

    for (let i = 0; i < activePath.length - 1; i++) {
      const src = activePath[i];
      const tgt = activePath[i + 1];
      keys.add(`${src}->${tgt}`);
      keys.add(`${tgt}->${src}`);
    }
    return keys;
  }, [activePath]);

  const adjacencyMap = useMemo(() => {
    const map = new Map<string, Set<string>>();
    for (const l of visibleLinks) {
      const srcId = typeof l.source === "object" ? (l.source as GraphNode).id : l.source;
      const tgtId = typeof l.target === "object" ? (l.target as GraphNode).id : l.target;
      let srcSet = map.get(srcId);
      if (!srcSet) {
        srcSet = new Set();
        map.set(srcId, srcSet);
      }
      srcSet.add(tgtId);
      let tgtSet = map.get(tgtId);
      if (!tgtSet) {
        tgtSet = new Set();
        map.set(tgtId, tgtSet);
      }
      tgtSet.add(srcId);
    }
    return map;
  }, [visibleLinks]);

  const isDenseLinkGraph = visibleLinks.length > 60;

  const measureCachedText = useCallback(
    (ctx: CanvasRenderingContext2D, font: string, text: string) => {
      const key = `${font}::${text}`;
      const cached = labelWidthCacheRef.current.get(key);
      if (cached !== undefined) return cached;
      const measured = ctx.measureText(text).width;
      if (labelWidthCacheRef.current.size > 1500) {
        labelWidthCacheRef.current.clear();
      }
      labelWidthCacheRef.current.set(key, measured);
      return measured;
    },
    []
  );

  const emitCurrentViewport = useCallback(
    (zoomPayload?: { k?: number; x?: number; y?: number }) => {
      if (!onViewportChange || !fgRef.current) return;
      const fg = fgRef.current as unknown as {
        centerAt?: () => { x?: number; y?: number };
        zoom?: () => number;
      };
      const k =
        typeof zoomPayload?.k === "number" && zoomPayload.k > 0
          ? zoomPayload.k
          : typeof fg.zoom === "function"
          ? fg.zoom()
          : 1;
      const center =
        typeof zoomPayload?.x === "number" && typeof zoomPayload?.y === "number"
          ? { x: zoomPayload.x, y: zoomPayload.y }
          : typeof fg.centerAt === "function"
          ? fg.centerAt()
          : { x: 0, y: 0 };
      if (!k || typeof center?.x !== "number" || typeof center?.y !== "number") return;
      onViewportChange({
        centerX: center.x,
        centerY: center.y,
        widthWorld: dimensions.width / k,
        heightWorld: dimensions.height / k,
      });
    },
    [onViewportChange, dimensions.width, dimensions.height]
  );

  const focusNodeIfPositioned = useCallback(
    (nodeId: string | null) => {
      if (!nodeId || !fgRef.current) return false;
      const n = hydratedNodes.find((node) => node.id === nodeId) as (GraphNode & { x?: number; y?: number }) | undefined;
      if (n && typeof n.x === "number" && typeof n.y === "number") {
        fgRef.current.centerAt(n.x, n.y, prefersReducedMotion ? 0 : 700);
        fgRef.current.zoom(2.0, prefersReducedMotion ? 0 : 700);
        return true;
      }
      return false;
    },
    [hydratedNodes, prefersReducedMotion]
  );

  const focusExpandedGroup = useCallback(
    (groupId: string | null) => {
      if (!groupId || !fgRef.current) return false;
      const members = hydratedNodes.filter(
        (n) => n.node_kind !== "group" && n.group_id === groupId
      ) as Array<GraphNode & { x?: number; y?: number }>;
      if (members.length === 0) return false;
      const duration = prefersReducedMotion ? 0 : 450;
      if (members.length <= 2) {
        const positioned = members.filter(
          (m) => typeof m.x === "number" && typeof m.y === "number"
        );
        if (positioned.length > 0) {
          const cx = positioned.reduce((s, m) => s + (m.x ?? 0), 0) / positioned.length;
          const cy = positioned.reduce((s, m) => s + (m.y ?? 0), 0) / positioned.length;
          fgRef.current.centerAt(cx, cy, duration);
          fgRef.current.zoom(1.6, duration);
          return true;
        }
      }
      fgRef.current.zoomToFit(duration, 96, (n: any) => n.group_id === groupId);
      return true;
    },
    [hydratedNodes, prefersReducedMotion]
  );

  const handleEngineStop = useCallback(() => {
    if (!fgRef.current) return;
    if (!focusNodeIfPositioned(selectedNodeId) && !focusExpandedGroup(focusGroupId)) {
      fgRef.current.zoomToFit(prefersReducedMotion ? 0 : 500, 84);
    }
    if (onViewportChange) {
      window.setTimeout(() => emitCurrentViewport(), prefersReducedMotion ? 20 : 520);
    }
  }, [
    selectedNodeId,
    focusGroupId,
    focusNodeIfPositioned,
    focusExpandedGroup,
    prefersReducedMotion,
    onViewportChange,
    emitCurrentViewport,
  ]);

  useEffect(() => {
    if (zoomToTrigger > 0 && fgRef.current) {
      fgRef.current.zoomToFit(prefersReducedMotion ? 0 : 500, 84);
      if (onViewportChange) {
        window.setTimeout(() => emitCurrentViewport(), prefersReducedMotion ? 20 : 520);
      }
    }
  }, [zoomToTrigger, prefersReducedMotion, onViewportChange, emitCurrentViewport]);

  useEffect(() => {
    if (!panRequest || !fgRef.current) return;
    fgRef.current.centerAt(panRequest.x, panRequest.y, prefersReducedMotion ? 0 : 350);
    if (onViewportChange) {
      window.setTimeout(() => emitCurrentViewport(), prefersReducedMotion ? 20 : 380);
    }
  }, [panRequest?.seq, prefersReducedMotion, onViewportChange, emitCurrentViewport]);

  useEffect(() => {
    const fg = fgRef.current;
    if (!fg || typeof fg.d3Force !== "function") return;

    const chargeForce = fg.d3Force("charge") as { strength?: (fn: (n: any) => number) => void } | undefined;
    chargeForce?.strength?.((n: any) => (n.node_kind === "group" ? -620 : -165));

    const linkForce = fg.d3Force("link") as { distance?: (fn: (l: any) => number) => void } | undefined;
    linkForce?.distance?.((l: any) => {
      if (l.relation === "INTER_GROUP") return 220;
      const weight = Number(l.weight ?? l.count ?? 1);
      return Math.max(90, 175 - Math.min(weight, 10) * 8);
    });

    let simNodes: any[] = [];
    const collideForce = (alpha: number) => {
      const strength = 0.55;
      for (let i = 0; i < simNodes.length; i++) {
        const a = simNodes[i];
        if (typeof a.x !== "number" || typeof a.y !== "number") continue;
        const rA = getNodeRadius(a);
        const isGroupA = a.node_kind === "group";

        for (let j = i + 1; j < simNodes.length; j++) {
          const b = simNodes[j];
          if (typeof b.x !== "number" || typeof b.y !== "number") continue;
          const rB = getNodeRadius(b);
          const isGroupB = b.node_kind === "group";

          let dx = b.x - a.x;
          let dy = b.y - a.y;
          if (dx === 0 && dy === 0) {
            const angle = ((i + j) % 8) * (Math.PI / 4);
            dx = Math.cos(angle) * 0.5;
            dy = Math.sin(angle) * 0.5;
          }

          if (isGroupA || isGroupB) {
            const rx = (isGroupA ? Math.max(rA, 82) : rA) + (isGroupB ? Math.max(rB, 82) : rB) + 20;
            const ry = rA + rB + 36;
            const nx = dx / rx;
            const ny = dy / ry;
            const distSq = nx * nx + ny * ny;
            if (distSq < 1 && distSq > 0) {
              const dist = Math.sqrt(distSq);
              const push = ((1 - dist) / dist) * strength * Math.max(alpha, 0.25);
              const px = dx * push * 0.5;
              const py = dy * push * 0.5;
              if (a.fx == null) a.x -= px;
              if (a.fy == null) a.y -= py;
              if (b.fx == null) b.x += px;
              if (b.fy == null) b.y += py;
            }
          } else {
            const minDist = rA + rB + 14;
            const distSq = dx * dx + dy * dy;
            if (distSq < minDist * minDist && distSq > 0) {
              const dist = Math.sqrt(distSq);
              const push = ((minDist - dist) / dist) * strength * Math.max(alpha, 0.2);
              const px = dx * push * 0.5;
              const py = dy * push * 0.5;
              if (a.fx == null) a.x -= px;
              if (a.fy == null) a.y -= py;
              if (b.fx == null) b.x += px;
              if (b.fy == null) b.y += py;
            }
          }
        }
      }
    };
    collideForce.initialize = (ns: any[]) => {
      simNodes = ns || [];
    };
    fg.d3Force("collide", collideForce as any);
    fg.d3ReheatSimulation?.();
  }, [visibleNodes, visibleLinks]);

  useEffect(() => {
    focusNodeIfPositioned(selectedNodeId);
  }, [selectedNodeId, focusNodeIfPositioned]);

  const getNodeColor = useCallback(
    (node: GraphNode): string => {
      if (node.node_kind === "group") {
        return "#6366F1";
      }
      if (colorBy === "tier") {
        return TIER_COLORS[node.tier || 1] || "#38BDF8";
      }
      return TYPE_COLORS[node.type] || "#8B5CF6";
    },
    [colorBy]
  );

  const handleRenderFramePre = useCallback(
    (ctx: CanvasRenderingContext2D) => {
      const transform = ctx.getTransform();
      const minX = -transform.e / transform.a;
      const minY = -transform.f / transform.d;
      const maxX = minX + ctx.canvas.width / transform.a;
      const maxY = minY + ctx.canvas.height / transform.d;

      const step = 32;
      const startX = Math.floor(minX / step) * step;
      const endX = Math.ceil(maxX / step) * step;
      const startY = Math.floor(minY / step) * step;
      const endY = Math.ceil(maxY / step) * step;

      ctx.save();
      ctx.fillStyle = isLightCanvas ? "rgba(0, 0, 0, 0.05)" : "rgba(255, 255, 255, 0.035)";
      for (let x = startX; x <= endX; x += step) {
        for (let y = startY; y <= endY; y += step) {
          ctx.fillRect(x - 0.75, y - 0.75, 1.5, 1.5);
        }
      }
      ctx.restore();
    },
    [isLightCanvas]
  );

  const paintNode = useCallback(
    (node: any, ctx: CanvasRenderingContext2D, globalScale: number) => {
      if (typeof node.x === "number" && typeof node.y === "number") {
        lastNodePosRef.current.set(node.id, { x: node.x, y: node.y });
        if (node.node_kind === "group") {
          lastGroupPosRef.current.set(node.id, { x: node.x, y: node.y });
        }
      }
      const activeHoverNode = hoverNodeRef.current;
      const activeHoverNeighbors = hoverNeighborsRef.current;
      const isGroup = node.node_kind === "group";
      const isSelected = selectedNodeId === node.id;
      const isHovered = activeHoverNode?.id === node.id;
      const isPathNode = highlightedPathNodes.has(node.id);
      const isDimmed = activeHoverNode !== null && !activeHoverNeighbors.has(node.id);

      const color = getNodeColor(node);
      const radius = getNodeRadius(node);
      const screenRadius = radius * globalScale;

      ctx.save();
      if (isDimmed) {
        ctx.globalAlpha = 0.18;
      }

      if (isHovered || isSelected || isPathNode) {
        ctx.shadowColor = isPathNode ? "#F59E0B" : isSelected ? "#38BDF8" : color;
        ctx.shadowBlur = isSelected ? 22 : isHovered ? 16 : 14;
      } else {
        ctx.shadowBlur = 0;
      }

      // Node fill
      ctx.beginPath();
      ctx.arc(node.x, node.y, radius, 0, 2 * Math.PI, false);
      if (isGroup) {
        ctx.fillStyle = isLightCanvas ? "rgba(99, 102, 241, 0.18)" : "rgba(99, 102, 241, 0.28)";
      } else {
        ctx.fillStyle = isPathNode ? "#F59E0B" : color;
      }
      ctx.fill();

      // Node border
      ctx.lineWidth = (isGroup || isSelected || isPathNode ? 2 : 1) / globalScale;
      ctx.strokeStyle = isSelected
        ? "#FFFFFF"
        : isPathNode
        ? "#FDE68A"
        : isGroup
        ? "#818CF8"
        : isLightCanvas
        ? "rgba(0, 0, 0, 0.3)"
        : "rgba(255, 255, 255, 0.25)";
      ctx.stroke();

      // Inside badge: member count for groups, glyph for entities/docs
      if (screenRadius > 5) {
        ctx.shadowBlur = 0;
        const innerText = isGroup ? String(node.size ?? 0) : GLYPH_MAP[node.type] || "•";
        const glyphSize = Math.max(isGroup ? radius * 0.68 : radius * 0.9, 3);
        ctx.font = `700 ${glyphSize}px Inter, sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = isGroup
          ? isLightCanvas
            ? "#312E81"
            : "#E0E7FF"
          : isPathNode
          ? "#09090b"
          : "#FFFFFF";
        ctx.fillText(innerText, node.x, node.y);
      }

      ctx.shadowBlur = 0;

      // Groups always show labels so top-level topics are readable immediately
      const shouldDrawLabel =
        isGroup || (globalScale > 1.1 && screenRadius > 4) || isHovered || isSelected || isPathNode;

      if (shouldDrawLabel && !isDimmed) {
        const fullLabel = String(node.name || "");
        const label =
          isGroup && !isHovered && !isSelected && fullLabel.length > 36
            ? `${fullLabel.slice(0, 35).trimEnd()}…`
            : fullLabel;
        const labelScale = isGroup ? Math.max(globalScale, 0.55) : globalScale;
        const fontSize = Math.max((isGroup ? 11.5 : 10) / labelScale, 3);
        const font = `${isGroup ? "600" : "400"} ${fontSize}px Inter, sans-serif`;
        ctx.font = font;
        ctx.textAlign = "center";
        ctx.textBaseline = "top";

        const textWidth = measureCachedText(ctx, font, label);
        const padding = 2.5 / labelScale;
        const bgY = node.y + radius + 3 / labelScale;

        ctx.fillStyle = isLightCanvas ? "rgba(255, 255, 255, 0.92)" : "rgba(9, 9, 11, 0.88)";
        ctx.fillRect(
          node.x - textWidth / 2 - padding,
          bgY - padding,
          textWidth + padding * 2,
          fontSize + padding * 2
        );

        ctx.fillStyle = isPathNode
          ? "#F59E0B"
          : isSelected
          ? isLightCanvas
            ? "#09090b"
            : "#FFFFFF"
          : isGroup
          ? isLightCanvas
            ? "#1E1B4B"
            : "#C7D2FE"
          : isLightCanvas
          ? "#18181b"
          : "#E4E4E7";
        ctx.fillText(label, node.x, bgY);
      }

      ctx.restore();
    },
    [selectedNodeId, highlightedPathNodes, getNodeColor, isLightCanvas, measureCachedText]
  );

  const paintLinkLabel = useCallback(
    (link: any, ctx: CanvasRenderingContext2D, globalScale: number) => {
      const src = typeof link.source === "object" ? link.source : null;
      const tgt = typeof link.target === "object" ? link.target : null;
      if (!src || !tgt || typeof src.x !== "number" || typeof tgt.x !== "number") return;

      const srcId = src.id;
      const tgtId = tgt.id;
      const isPathLink = activePathLinkKeys.has(`${srcId}->${tgtId}`);
      const isHoveredLink = hoverLinkRef.current === link;

      if (!showEdgeLabels && !isHoveredLink && !isPathLink) return;

      const rawRelation = String(link.relation || "RELATED");
      const weight = link.weight ?? link.count;
      const label =
        rawRelation === "INTER_GROUP" && weight
          ? `${weight} links`
          : weight && weight > 1
          ? `${rawRelation} (${weight})`
          : rawRelation;

      const midX = (src.x + tgt.x) / 2;
      const midY = (src.y + tgt.y) / 2;
      const fontSize = Math.max(9 / globalScale, 3.2);
      const font = `600 ${fontSize}px ui-monospace, SFMono-Regular, Menlo, monospace`;

      ctx.save();
      ctx.font = font;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      const textWidth = measureCachedText(ctx, font, label);
      const padX = 3 / globalScale;
      const padY = 2 / globalScale;

      ctx.fillStyle = isLightCanvas ? "rgba(255, 255, 255, 0.94)" : "rgba(9, 9, 11, 0.92)";
      ctx.fillRect(
        midX - textWidth / 2 - padX,
        midY - fontSize / 2 - padY,
        textWidth + padX * 2,
        fontSize + padY * 2
      );

      ctx.fillStyle = isPathLink
        ? "#F59E0B"
        : isHoveredLink
        ? "#38BDF8"
        : isLightCanvas
        ? "#334155"
        : "#CBD5E1";
      ctx.fillText(label, midX, midY);
      ctx.restore();
    },
    [activePathLinkKeys, showEdgeLabels, isLightCanvas, measureCachedText]
  );

  const getLinkParticles = useCallback(
    (link: any) => {
      if (prefersReducedMotion) return 0;
      const srcId = typeof link.source === "object" ? link.source.id : link.source;
      const tgtId = typeof link.target === "object" ? link.target.id : link.target;
      return activePathLinkKeys.has(`${srcId}->${tgtId}`) ? 5 : 0;
    },
    [activePathLinkKeys, prefersReducedMotion]
  );

  const getLinkColor = useCallback(
    (link: any) => {
      const srcId = typeof link.source === "object" ? link.source.id : link.source;
      const tgtId = typeof link.target === "object" ? link.target.id : link.target;
      const isPathLink = activePathLinkKeys.has(`${srcId}->${tgtId}`);
      if (isPathLink) return "#F59E0B";
      if (hoverLinkRef.current === link) return "#38BDF8";

      const activeHoverNode = hoverNodeRef.current;
      const activeHoverNeighbors = hoverNeighborsRef.current;
      if (activeHoverNode) {
        if (activeHoverNeighbors.has(srcId) && activeHoverNeighbors.has(tgtId)) {
          return isLightCanvas ? "rgba(0, 0, 0, 0.65)" : "rgba(255, 255, 255, 0.68)";
        }
        return isLightCanvas ? "rgba(0, 0, 0, 0.04)" : "rgba(255, 255, 255, 0.025)";
      }

      if (link.relation === "INTER_GROUP") {
        return isLightCanvas ? "rgba(99, 102, 241, 0.45)" : "rgba(129, 140, 248, 0.48)";
      }

      const weight = Number(link.weight ?? link.count ?? 1);
      if (isDenseLinkGraph && weight <= 1 && srcId !== selectedNodeId && tgtId !== selectedNodeId) {
        return isLightCanvas ? "rgba(100, 116, 139, 0.12)" : "rgba(148, 163, 184, 0.10)";
      }

      const tier = link.tier || 1;
      if (tier === 3) return "rgba(245, 158, 11, 0.42)";
      if (tier === 2) return isLightCanvas ? "rgba(0, 0, 0, 0.14)" : "rgba(255, 255, 255, 0.18)";
      return isLightCanvas ? "rgba(0, 0, 0, 0.25)" : "rgba(255, 255, 255, 0.35)";
    },
    [activePathLinkKeys, isDenseLinkGraph, isLightCanvas, selectedNodeId]
  );

  const getLinkWidth = useCallback(
    (link: any) => {
      const srcId = typeof link.source === "object" ? link.source.id : link.source;
      const tgtId = typeof link.target === "object" ? link.target.id : link.target;
      if (activePathLinkKeys.has(`${srcId}->${tgtId}`)) return 2.8;
      if (hoverLinkRef.current === link) return 2.4;
      if (link.relation === "INTER_GROUP") {
        const w = Number(link.weight ?? link.count ?? 1);
        return Math.min(5.5, 1 + Math.log1p(w) * 1.15);
      }
      if (typeof link.count === "number" && link.count > 1) {
        return Math.min(3.5, 1 + Math.log1p(link.count) * 0.7);
      }
      return link.tier === 1 ? 1.5 : 1.0;
    },
    [activePathLinkKeys]
  );

  const getLinkLineDash = useCallback(
    (link: any): number[] | null => {
      const srcId = typeof link.source === "object" ? link.source.id : link.source;
      const tgtId = typeof link.target === "object" ? link.target.id : link.target;
      if (activePathLinkKeys.has(`${srcId}->${tgtId}`)) return null;
      return link.tier === 3 && link.relation !== "INTER_GROUP" ? [3, 3] : null;
    },
    [activePathLinkKeys]
  );

  const handleExpandNeighbors = (node: GraphNode) => {
    if (onExpandNeighbors) {
      onExpandNeighbors(node);
    } else {
      onSelectNode(node);
      toast.info(`Focused neighborhood of ${node.name}`);
    }
  };

  const handleHideNode = (node: GraphNode) => {
    setHiddenNodeIds((prev) => new Set([...prev, node.id]));
    toast.info(`Hidden node "${node.name}" from current canvas view`);
  };

  const handlePinNode = (node: any) => {
    if (node.fx !== undefined && node.fx !== null) {
      delete node.fx;
      delete node.fy;
      toast.info(`Unpinned ${node.name}`);
    } else {
      node.fx = node.x;
      node.fy = node.y;
      toast.success(`Pinned ${node.name} at (${Math.round(node.x)}, ${Math.round(node.y)})`);
    }
  };

  return (
    <div
      ref={containerRef}
      style={{ backgroundColor: canvasBg }}
      className="relative w-full h-full rounded-none overflow-hidden cursor-grab active:cursor-grabbing select-none"
    >
      <ForceGraph2D
        ref={fgRef}
        width={dimensions.width}
        height={dimensions.height}
        graphData={stableGraphData}
        backgroundColor={canvasBg}
        nodeCanvasObject={paintNode}
        nodePointerAreaPaint={(node: any, color, ctx, globalScale = 1) => {
          const radius = getNodeRadius(node);
          ctx.fillStyle = color;
          ctx.beginPath();
          ctx.arc(node.x, node.y, radius + 6, 0, 2 * Math.PI, false);
          ctx.fill();
          if (node.node_kind === "group") {
            const fullLabel = String(node.name || "");
            const label =
              fullLabel.length > 36 ? `${fullLabel.slice(0, 35).trimEnd()}…` : fullLabel;
            const labelScale = Math.max(globalScale || 1, 0.55);
            const fontSize = Math.max(11.5 / labelScale, 3);
            const font = `600 ${fontSize}px Inter, sans-serif`;
            ctx.font = font;
            const textWidth = measureCachedText(ctx, font, label);
            const padding = 4 / labelScale;
            const bgY = node.y + radius + 3 / labelScale;
            ctx.fillRect(
              node.x - textWidth / 2 - padding,
              bgY - padding,
              textWidth + padding * 2,
              fontSize + padding * 2
            );
          }
        }}
        linkColor={getLinkColor}
        linkWidth={getLinkWidth}
        linkLineDash={getLinkLineDash}
        linkHoverPrecision={2}
        linkCanvasObjectMode={() => "after"}
        linkCanvasObject={paintLinkLabel}
        linkDirectionalParticles={getLinkParticles}
        linkDirectionalParticleSpeed={0.006}
        linkDirectionalParticleWidth={3}
        linkDirectionalParticleColor={() => "#FDE68A"}
        onNodeHover={(node: any) => {
          const next = node || null;
          if (hoverNodeRef.current?.id === next?.id) return;
          hoverNodeRef.current = next;
          const neighbors = new Set<string>();
          if (next) {
            neighbors.add(next.id);
            const adj = adjacencyMap.get(next.id);
            if (adj) adj.forEach((nId) => neighbors.add(nId));
          }
          hoverNeighborsRef.current = neighbors;
          const fg = fgRef.current as unknown as { zoom?: (k?: number) => number } | undefined;
          const k = fg?.zoom?.();
          if (typeof k === "number") fg?.zoom?.(k);
        }}
        onLinkHover={(link: any) => {
          const next = link || null;
          if (hoverLinkRef.current === next) return;
          hoverLinkRef.current = next;
          const fg = fgRef.current as unknown as { zoom?: (k?: number) => number } | undefined;
          const k = fg?.zoom?.();
          if (typeof k === "number") fg?.zoom?.(k);
        }}
        onZoom={(payload: any) => emitCurrentViewport(payload)}
        onZoomEnd={(payload: any) => emitCurrentViewport(payload)}
        onNodeClick={(node: any) => {
          if (typeof node?.x === "number" && typeof node?.y === "number") {
            lastNodePosRef.current.set(node.id, { x: node.x, y: node.y });
            if (node.node_kind === "group") {
              lastGroupPosRef.current.set(node.id, { x: node.x, y: node.y });
            }
          }
          onSelectNode(node);
        }}
        onNodeRightClick={(node: any, event: MouseEvent) => {
          event.preventDefault();
          setContextMenu({
            node,
            position: { x: event.clientX, y: event.clientY },
          });
        }}
        onEngineStop={handleEngineStop}
        onRenderFramePre={handleRenderFramePre}
        warmupTicks={70}
        cooldownTicks={80}
        d3VelocityDecay={0.4}
      />

      {contextMenu && (
        <NodeContextMenu
          node={contextMenu.node}
          position={contextMenu.position}
          onClose={() => setContextMenu(null)}
          onExpandNeighbors={handleExpandNeighbors}
          onHideNode={handleHideNode}
          onPinNode={handlePinNode}
        />
      )}
    </div>
  );
}
