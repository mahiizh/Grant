import { useState, useMemo, useEffect, useCallback, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { GraphCanvas2D } from "../features/GraphCanvas2D";
import { GraphLegend } from "../features/GraphLegend";
import { GraphMinimap, MinimapViewport } from "../features/GraphMinimap";
import { NodeInspectorPanel } from "../features/NodeInspectorPanel";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import {
  Network,
  ZoomIn,
  Search,
  Layers,
  AlertCircle,
  Loader2,
  X,
  Minimize2,
  Upload,
} from "lucide-react";
import { toast } from "sonner";
import { GraphGroupDetailData, GraphLink, GraphNode, GraphSearchResult } from "../types/graph";
import {
  fetchGraphGroupDetail,
  useGraphGroups,
  useGraphSearch,
  useEntityNeighbors,
} from "../lib/api/hooks/useGraph";

export function GraphPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();

  // Top-level community groups
  const { data: groupsData, isLoading, error, refetch } = useGraphGroups();

  // Expanded groups map: group_id -> detail payload
  const [expandedGroups, setExpandedGroups] = useState<Record<string, GraphGroupDetailData>>({});
  const expandedGroupsRef = useRef<Record<string, GraphGroupDetailData>>({});
  expandedGroupsRef.current = expandedGroups;
  const [expandingGroupId, setExpandingGroupId] = useState<string | null>(null);
  const [focusedGroupId, setFocusedGroupId] = useState<string | null>(null);

  // Selected entity / node & 1-hop neighbors overlay
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [neighborTargetId, setNeighborTargetId] = useState<string | null>(null);
  const { data: neighborsData } = useEntityNeighbors(neighborTargetId);

  // Canvas appearance & interaction controls (2D only)
  const [colorBy, setColorBy] = useState<"type" | "tier">("type");
  const [zoomTrigger, setZoomTrigger] = useState(0);
  const [showInspector, setShowInspector] = useState(false);
  const [showUnconnected, setShowUnconnected] = useState(false);
  const [showAllEdges, setShowAllEdges] = useState(false);
  const [inspectGroupId, setInspectGroupId] = useState<string | null>(null);
  const [canvasViewport, setCanvasViewport] = useState<MinimapViewport | null>(null);
  const [panRequest, setPanRequest] = useState<{ x: number; y: number; seq: number } | null>(null);

  // Search box state
  const [searchQuery, setSearchQuery] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const searchBoxRef = useRef<HTMLDivElement>(null);
  const { data: searchResults = [], isFetching: searchLoading } = useGraphSearch(searchQuery);

  // Fetch & expand a group in place while keeping other groups collapsed/unchanged
  const expandGroup = useCallback(
    async (groupId: string) => {
      if (expandedGroupsRef.current[groupId]) {
        setFocusedGroupId(groupId);
        setInspectGroupId(groupId);
        setShowInspector(true);
        return;
      }
      setExpandingGroupId(groupId);
      try {
        const detail = await queryClient.fetchQuery({
          queryKey: ["graph-group-detail", groupId, 150],
          queryFn: () => fetchGraphGroupDetail(groupId, 150),
        });
        setExpandedGroups((prev) => ({ ...prev, [groupId]: detail }));
        setFocusedGroupId(groupId);
        setInspectGroupId(groupId);
        setShowInspector(true);
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "Failed to expand group");
      } finally {
        setExpandingGroupId((prev) => (prev === groupId ? null : prev));
      }
    },
    [queryClient]
  );

  const collapseGroup = useCallback(
    (groupId: string) => {
      const collapsedGroupNodes = expandedGroupsRef.current[groupId]?.nodes ?? [];
      setExpandedGroups((prev) => {
        const next = { ...prev };
        delete next[groupId];
        return next;
      });
      setFocusedGroupId((prev) => (prev === groupId ? null : prev));
      setInspectGroupId((prev) => (prev === groupId ? null : prev));
      if (selectedNodeId && collapsedGroupNodes.some((n) => n.id === selectedNodeId)) {
        setSelectedNodeId(null);
        setNeighborTargetId(null);
        setShowInspector(false);
      } else if (inspectGroupId === groupId && !selectedNodeId) {
        setShowInspector(false);
      }
    },
    [selectedNodeId, inspectGroupId]
  );

  const collapseAllGroups = useCallback(() => {
    setExpandedGroups({});
    setFocusedGroupId(null);
    setInspectGroupId(null);
    setSelectedNodeId(null);
    setNeighborTargetId(null);
    setShowInspector(false);
  }, []);

  // Support deep link from CommandMenu (/graph?entity=...&group=...)
  useEffect(() => {
    const entityParam = searchParams.get("entity");
    const groupParam = searchParams.get("group");
    if (!entityParam && !groupParam) return;

    const activate = async () => {
      if (groupParam) {
        if (groupParam === "grp_unconnected") {
          setShowUnconnected(true);
        }
        await expandGroup(groupParam);
      }
      if (entityParam) {
        setSelectedNodeId(entityParam);
        setNeighborTargetId(entityParam);
        setShowInspector(true);
      }
    };
    void activate();

    const next = new URLSearchParams(searchParams);
    next.delete("entity");
    next.delete("group");
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams, expandGroup]);

  // Close search dropdown when clicking outside
  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      if (searchBoxRef.current && !searchBoxRef.current.contains(e.target as Node)) {
        setSearchOpen(false);
      }
    };
    document.addEventListener("mousedown", onMouseDown);
    return () => document.removeEventListener("mousedown", onMouseDown);
  }, []);

  // Select a search hit: expand its group, center & highlight entity, load 1-hop neighbors
  const handleSelectSearchHit = useCallback(
    async (hit: GraphSearchResult) => {
      setSearchOpen(false);
      setSearchQuery(hit.name);
      if (hit.group_id) {
        if (hit.group_id === "grp_unconnected") {
          setShowUnconnected(true);
        }
        await expandGroup(hit.group_id);
      }
      setSelectedNodeId(hit.entity_id);
      setNeighborTargetId(hit.entity_id);
      setShowInspector(true);
    },
    [expandGroup]
  );

  const unconnectedCount = useMemo(() => {
    if (!groupsData) return 0;
    if (typeof groupsData.unconnected_count === "number" && groupsData.unconnected_count > 0) {
      return groupsData.unconnected_count;
    }
    return groupsData.groups
      .filter((g) => g.is_unconnected || g.group_id === "grp_unconnected")
      .reduce((acc, g) => acc + g.size, 0);
  }, [groupsData]);

  // Merge collapsed groups + expanded group members + loaded 1-hop neighbors
  const { canvasNodes, canvasLinks, totalIntraLinks, shownIntraLinks, truncationMessages } =
    useMemo(() => {
      const groups = groupsData?.groups ?? [];
      const interEdges = groupsData?.edges ?? [];
      const expandedIds = new Set(Object.keys(expandedGroups));

      const nodeMap = new Map<string, GraphNode>();
      const intraLinkMap = new Map<string, GraphLink>();
      const overlayLinkMap = new Map<string, GraphLink>();
      const truncations: string[] = [];

      // 1. Collapsed group bubbles (hide singletons group by default unless toggled on)
      for (const g of groups) {
        const isUnconnected = Boolean(g.is_unconnected || g.group_id === "grp_unconnected");
        if (isUnconnected && !showUnconnected) continue;
        if (expandedIds.has(g.group_id)) continue;
        nodeMap.set(g.group_id, {
          id: g.group_id,
          name: g.label,
          type: "group",
          node_kind: "group",
          description: isUnconnected
            ? `Unconnected entities with no visible co-occurrence edges (${g.size}). Click to expand.`
            : `Topic community "${g.label}" (${g.size} entities). Click to expand.`,
          source_kind: null,
          source_kinds: [],
          degree: g.size,
          group_id: g.group_id,
          size: g.size,
          top_entities: g.top_entities,
          tier: 1,
        });
      }

      // 2. Expanded group member nodes & intra-group edges
      const groupAnchorMap = new Map<string, string>();
      for (const [groupId, detail] of Object.entries(expandedGroups)) {
        if (detail.truncated) {
          truncations.push(
            `Group "${detail.label}" showing ${detail.shown_nodes} of ${detail.total_nodes} entities`
          );
        }
        for (const n of detail.nodes) {
          nodeMap.set(n.id, n);
          if (!groupAnchorMap.has(groupId)) {
            groupAnchorMap.set(groupId, n.id);
          }
        }
        for (const l of detail.links) {
          const key = `${l.source}__${l.target}__${l.relation}`;
          if (!intraLinkMap.has(key)) intraLinkMap.set(key, l);
        }
      }

      // 3. Inter-group edges between groups (or bridged to the expanded group's hub entity)
      for (const edge of interEdges) {
        const resolvedSrc = nodeMap.has(edge.source)
          ? edge.source
          : groupAnchorMap.get(edge.source);
        const resolvedTgt = nodeMap.has(edge.target)
          ? edge.target
          : groupAnchorMap.get(edge.target);
        if (resolvedSrc && resolvedTgt && resolvedSrc !== resolvedTgt) {
          const key = `${resolvedSrc}__${resolvedTgt}__INTER_GROUP`;
          if (!overlayLinkMap.has(key)) {
            overlayLinkMap.set(key, {
              source: resolvedSrc,
              target: resolvedTgt,
              relation: "INTER_GROUP",
              tier: 2,
              weight: edge.weight,
              count: edge.weight,
            });
          }
        }
      }

      // 4. 1-hop neighbor overlay (for searched / focused entity)
      if (neighborsData) {
        if (neighborsData.truncated) {
          truncations.push(
            `Neighbors capped at ${neighborsData.shown_neighbors} of ${neighborsData.total_neighbors}`
          );
        }
        for (const n of neighborsData.nodes) {
          if (!nodeMap.has(n.id)) {
            nodeMap.set(n.id, n);
          }
        }
        for (const l of neighborsData.links) {
          const key = `${l.source}__${l.target}__${l.relation}`;
          if (!overlayLinkMap.has(key)) {
            overlayLinkMap.set(key, l);
          }
        }
      }

      const allIntra = Array.from(intraLinkMap.values());
      let visibleIntra = allIntra;
      if (!showAllEdges && allIntra.length > 60) {
        const sorted = [...allIntra].sort(
          (a, b) => Number(b.count ?? b.weight ?? 1) - Number(a.count ?? a.weight ?? 1)
        );
        const kept = new Set<GraphLink>();
        sorted.forEach((link, idx) => {
          const weight = Number(link.count ?? link.weight ?? 1);
          const touchesSelected =
            Boolean(selectedNodeId) &&
            (link.source === selectedNodeId || link.target === selectedNodeId);
          if (idx < 80 || weight >= 2 || touchesSelected) {
            kept.add(link);
          }
        });
        visibleIntra = Array.from(kept);
      }

      return {
        canvasNodes: Array.from(nodeMap.values()),
        canvasLinks: [...visibleIntra, ...Array.from(overlayLinkMap.values())],
        totalIntraLinks: allIntra.length,
        shownIntraLinks: visibleIntra.length,
        truncationMessages: truncations,
      };
    }, [
      groupsData,
      expandedGroups,
      neighborsData,
      showUnconnected,
      showAllEdges,
      selectedNodeId,
    ]);

  const handleToggleUnconnected = useCallback(() => {
    setShowUnconnected((prev) => {
      const next = !prev;
      if (!next && expandedGroups["grp_unconnected"]) {
        collapseGroup("grp_unconnected");
      }
      return next;
    });
  }, [expandedGroups, collapseGroup]);

  const selectedNode = useMemo(
    () => canvasNodes.find((n) => n.id === selectedNodeId) || null,
    [canvasNodes, selectedNodeId]
  );

  // Highlight selected entity + its direct neighbors on canvas
  const highlightedNodes = useMemo(() => {
    const s = new Set<string>();
    if (!selectedNodeId) return s;
    s.add(selectedNodeId);
    if (neighborTargetId === selectedNodeId && neighborsData) {
      for (const n of neighborsData.nodes) s.add(n.id);
    }
    return s;
  }, [selectedNodeId, neighborTargetId, neighborsData]);

  const handleSelectCanvasNode = useCallback(
    (node: GraphNode) => {
      if (node.node_kind === "group") {
        void expandGroup(node.id);
        return;
      }
      setFocusedGroupId(null);
      setSelectedNodeId(node.id);
      setNeighborTargetId(node.id);
      setShowInspector(true);
    },
    [expandGroup]
  );

  const handleSelectInspectorNode = useCallback(
    (nodeId: string) => {
      setSelectedNodeId(nodeId);
      setNeighborTargetId(nodeId);
      setShowInspector(true);
    },
    []
  );

  const expandedList = Object.values(expandedGroups);
  const expandedGroupIds = useMemo(
    () => new Set(Object.keys(expandedGroups)),
    [expandedGroups]
  );
  const activeExpandedGroup = useMemo(() => {
    const gid = selectedNode?.group_id || inspectGroupId;
    if (gid && expandedGroups[gid]) return expandedGroups[gid];
    return expandedList[0] ?? null;
  }, [selectedNode?.group_id, inspectGroupId, expandedGroups, expandedList]);

  return (
    <div className="flex flex-col h-full bg-zinc-950 overflow-hidden select-none">
      {/* Top Graph Toolbar */}
      <div className="min-h-12 py-1.5 border-b border-zinc-800/80 bg-zinc-950/90 backdrop-blur-md px-4 flex flex-wrap items-center justify-between gap-3 shrink-0 z-20">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2 text-zinc-100 font-semibold text-sm">
            <Network className="h-4 w-4 text-amber-400" />
            <span className="tracking-tight">Graph Explorer</span>
          </div>

          <Badge variant="secondary" className="font-mono text-[10px] text-zinc-400 tabular-nums">
            {groupsData
              ? `${groupsData.groups.filter((g) => !(g.is_unconnected || g.group_id === "grp_unconnected") || showUnconnected).length} groups · ${groupsData.total_entities} entities`
              : "Loading groups..."}
          </Badge>

          {groupsData?.cached && (
            <Badge
              variant="outline"
              className="font-mono text-[10px] text-emerald-400 border-emerald-500/30"
            >
              cached
            </Badge>
          )}
        </div>

        {/* Search Box */}
        <div ref={searchBoxRef} className="relative flex-1 max-w-md min-w-[220px]">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-zinc-500" />
          <input
            type="text"
            value={searchQuery}
            onFocus={() => setSearchOpen(true)}
            onChange={(e) => {
              setSearchQuery(e.target.value);
              setSearchOpen(true);
            }}
            placeholder="Search visible entities to locate & expand..."
            className="w-full h-8 pl-8 pr-8 rounded-md bg-zinc-900 border border-zinc-800 text-xs text-zinc-200 placeholder:text-zinc-500 focus:outline-none focus:border-amber-500/60"
            aria-label="Search entities"
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => {
                setSearchQuery("");
                setSearchOpen(false);
              }}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-zinc-500 hover:text-zinc-200 cursor-pointer"
              title="Clear search"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}

          {searchOpen && searchQuery.trim().length > 0 && (
            <div className="absolute left-0 right-0 top-9 z-40 rounded-lg border border-zinc-800 bg-zinc-950/95 backdrop-blur-md shadow-2xl max-h-72 overflow-y-auto p-1">
              {searchLoading ? (
                <div className="flex items-center gap-2 p-2.5 text-xs text-zinc-400">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-400" />
                  <span>Searching entities...</span>
                </div>
              ) : searchResults.length === 0 ? (
                <div className="p-2.5 text-xs text-zinc-500">
                  No visible entities match "{searchQuery}".
                </div>
              ) : (
                searchResults.map((hit) => (
                  <button
                    key={hit.entity_id}
                    type="button"
                    onClick={() => void handleSelectSearchHit(hit)}
                    className="w-full text-left px-2.5 py-2 rounded-md hover:bg-zinc-900 transition-colors flex items-center justify-between gap-2 cursor-pointer"
                  >
                    <div className="min-w-0">
                      <div className="text-xs font-medium text-zinc-100 truncate">{hit.name}</div>
                      <div className="text-[10px] font-mono text-zinc-500 truncate">
                        {hit.entity_type} · {hit.group_label}
                      </div>
                    </div>
                    <Badge variant="outline" className="text-[10px] font-mono text-indigo-300 shrink-0">
                      deg {hit.degree}
                    </Badge>
                  </button>
                ))
              )}
            </div>
          )}
        </div>

        {/* Canvas Actions */}
        <div className="flex items-center gap-2">
          {unconnectedCount > 0 && (
            <button
              type="button"
              onClick={handleToggleUnconnected}
              aria-pressed={showUnconnected}
              className={`h-7 px-2.5 rounded-md border text-xs font-mono flex items-center gap-1.5 transition-colors cursor-pointer ${
                showUnconnected
                  ? "border-amber-500/50 bg-amber-500/15 text-amber-300"
                  : "border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-zinc-400 hover:text-zinc-200"
              }`}
              title="Toggle entities with no visible co-occurrence edges"
            >
              Unconnected ({unconnectedCount})
            </button>
          )}

          {expandedList.length > 0 && (
            <Button
              variant="outline"
              size="sm"
              onClick={collapseAllGroups}
              className="h-7 text-xs font-mono border-indigo-500/40 bg-indigo-500/10 text-indigo-300 hover:bg-indigo-500/20 px-2.5 cursor-pointer"
            >
              <Minimize2 className="h-3 w-3 mr-1" />
              Collapse ({expandedList.length})
            </Button>
          )}

          {totalIntraLinks > 60 && (
            <button
              type="button"
              onClick={() => setShowAllEdges((prev) => !prev)}
              aria-pressed={showAllEdges}
              className={`h-7 px-2.5 rounded-md border text-xs font-mono flex items-center gap-1.5 transition-colors cursor-pointer ${
                showAllEdges
                  ? "border-amber-500/50 bg-amber-500/15 text-amber-300"
                  : "border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-zinc-300"
              }`}
              title="Toggle dense intra-group co-occurrence edge filtering"
            >
              {showAllEdges
                ? `Edges: All (${totalIntraLinks})`
                : `Edges: Focused (${shownIntraLinks}/${totalIntraLinks})`}
            </button>
          )}

          <button
            type="button"
            onClick={() => setColorBy(colorBy === "type" ? "tier" : "type")}
            className="h-7 px-2.5 rounded-md border border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-xs font-mono text-zinc-300 flex items-center gap-1.5 transition-colors cursor-pointer"
            title="Toggle coloring by Node Type or Provenance Tier"
          >
            <Layers className="h-3 w-3 text-amber-400" />
            {colorBy === "type" ? "Color: Type" : "Color: Tier"}
          </button>

          <Button
            variant="outline"
            size="sm"
            onClick={() => setZoomTrigger((prev) => prev + 1)}
            className="h-7 text-xs font-mono border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-zinc-300 px-2 cursor-pointer"
            title="Zoom to fit graph"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>

      {/* Expanded group chips + truncation notices */}
      {(expandedList.length > 0 || truncationMessages.length > 0) && (
        <div className="border-b border-zinc-800/70 bg-zinc-950/80 px-4 py-1.5 flex flex-wrap items-center gap-2 text-[11px] shrink-0">
          {expandedList.map((g) => (
            <span
              key={g.group_id}
              className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full border border-indigo-500/40 bg-indigo-500/15 text-indigo-200 font-mono"
            >
              <button
                type="button"
                onClick={() => {
                  setSelectedNodeId(null);
                  setNeighborTargetId(null);
                  setFocusedGroupId(g.group_id);
                  setInspectGroupId(g.group_id);
                  setShowInspector(true);
                }}
                className="hover:text-white cursor-pointer"
                title={`Browse members of ${g.label}`}
              >
                {g.label} ({g.shown_nodes})
              </button>
              <button
                type="button"
                onClick={() => collapseGroup(g.group_id)}
                className="text-indigo-300 hover:text-white cursor-pointer"
                title={`Collapse ${g.label}`}
              >
                <X className="h-3 w-3" />
              </button>
            </span>
          ))}
          {truncationMessages.map((msg) => (
            <span
              key={msg}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-amber-500/40 bg-amber-500/10 text-amber-300 font-mono"
            >
              {msg}
            </span>
          ))}
        </div>
      )}

      {/* Main Canvas + Inspector Layout */}
      <div className="flex-1 flex min-h-0 overflow-hidden">
        <div className="relative flex-1 min-w-0 h-full overflow-hidden">
          {isLoading ? (
            <div className="flex flex-col items-center justify-center h-full text-zinc-400 space-y-3">
              <Loader2 className="h-7 w-7 animate-spin text-amber-400" />
              <div className="text-sm font-medium text-zinc-200">
                Computing topic communities...
              </div>
              <div className="text-xs text-zinc-500">
                Building your ACL-filtered entity graph and clustering topics
              </div>
            </div>
          ) : error ? (
            <div className="flex flex-col items-center justify-center h-full p-6 text-center space-y-3">
              <AlertCircle className="h-8 w-8 text-rose-500" />
              <div className="text-sm font-medium text-zinc-200">Failed to load graph</div>
              <div className="text-xs text-zinc-400 max-w-md">{String(error)}</div>
              <Button size="sm" variant="outline" onClick={() => void refetch()}>
                Retry
              </Button>
            </div>
          ) : canvasNodes.length === 0 ? (
            (groupsData?.groups.length ?? 0) > 0 && unconnectedCount > 0 ? (
              <div className="flex flex-col items-center justify-center h-full p-6 text-center space-y-3">
                <Network className="h-10 w-10 text-zinc-700" />
                <div className="text-sm font-medium text-zinc-200">
                  All {unconnectedCount} visible entities are unconnected
                </div>
                <p className="text-xs text-zinc-500 max-w-sm">
                  Isolated entities with no visible edges are collapsed into the Unconnected group.
                </p>
                <Button
                  size="sm"
                  onClick={() => setShowUnconnected(true)}
                  className="bg-amber-500 hover:bg-amber-400 text-zinc-950 font-semibold cursor-pointer"
                >
                  Show Unconnected ({unconnectedCount})
                </Button>
              </div>
            ) : (
              <div className="flex flex-col items-center justify-center h-full p-6 text-center space-y-3">
                <Network className="h-10 w-10 text-zinc-700" />
                <div className="text-sm font-medium text-zinc-200">No documents indexed yet</div>
                <p className="text-xs text-zinc-500 max-w-sm">
                  Upload and index documents to extract entities and explore topic communities here.
                </p>
                <Button
                  size="sm"
                  onClick={() => navigate("/documents")}
                  className="bg-amber-500 hover:bg-amber-400 text-zinc-950 font-semibold cursor-pointer"
                >
                  <Upload className="h-3.5 w-3.5 mr-1.5" />
                  Go to Documents
                </Button>
              </div>
            )
          ) : (
            <GraphCanvas2D
              nodes={canvasNodes}
              links={canvasLinks}
              colorBy={colorBy}
              selectedNodeId={selectedNodeId}
              onSelectNode={handleSelectCanvasNode}
              onExpandNeighbors={(node) => {
                setFocusedGroupId(null);
                setSelectedNodeId(node.id);
                setNeighborTargetId(node.id);
                setShowInspector(true);
              }}
              activePath={null}
              highlightedPathNodes={highlightedNodes}
              zoomToTrigger={zoomTrigger}
              focusGroupId={focusedGroupId}
              panRequest={panRequest}
              onViewportChange={setCanvasViewport}
            />
          )}

          {expandingGroupId && (
            <div className="absolute top-4 left-1/2 -translate-x-1/2 z-20 px-3 py-1.5 rounded-full border border-indigo-500/40 bg-zinc-950/90 text-xs font-mono text-indigo-200 flex items-center gap-2 shadow-lg">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-indigo-400" />
              Expanding topic group...
            </div>
          )}

          {canvasNodes.length > 0 && (
            <>
              <GraphLegend colorBy={colorBy} />
              <GraphMinimap
                nodes={canvasNodes}
                links={canvasLinks}
                selectedNodeId={selectedNodeId}
                viewport={canvasViewport}
                onMinimapClick={(x, y) =>
                  setPanRequest((prev) => ({ x, y, seq: (prev?.seq ?? 0) + 1 }))
                }
              />
              <div className="absolute bottom-4 left-1/2 -translate-x-1/2 z-10 pointer-events-none hidden xl:block">
                <div className="px-3 py-1 rounded-full border border-zinc-800/80 bg-zinc-950/80 backdrop-blur-sm text-[11px] font-mono text-zinc-400">
                  {expandedList.length > 0
                    ? "Click an entity to inspect · Click × on an expanded chip to collapse"
                    : "Click a group to expand · Hover an edge for relation label"}
                </div>
              </div>
            </>
          )}
        </div>

        {/* Right Side Panel: Entity / Group Inspector */}
        {showInspector && (
          <div className="w-[360px] shrink-0 h-full overflow-hidden">
            <NodeInspectorPanel
              node={selectedNode}
              nodes={canvasNodes}
              links={canvasLinks}
              expandedGroup={activeExpandedGroup}
              onSelectNode={handleSelectInspectorNode}
              onExpandGroup={(gid) => void expandGroup(gid)}
              onCollapseGroup={collapseGroup}
              expandedGroupIds={expandedGroupIds}
              onLoadNeighbors={(eid) => {
                setSelectedNodeId(eid);
                setNeighborTargetId(eid);
              }}
              onClose={() => setShowInspector(false)}
            />
          </div>
        )}
      </div>
    </div>
  );
}

export default GraphPage;
