import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "../components/ui/tabs";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { GraphGroupDetailData, GraphLink, GraphNode } from "../types/graph";
import { useEntityDetail } from "../lib/api/hooks/useGraph";
import {
  ArrowRight,
  Layers,
  Copy,
  Check,
  X,
  Compass,
  FileText,
  MessageSquare,
  Maximize2,
  Minimize2,
  Search,
  Users,
} from "lucide-react";
import { toast } from "sonner";

export interface NodeInspectorPanelProps {
  node: GraphNode | null;
  nodes: GraphNode[];
  links: GraphLink[];
  onSelectNode: (nodeId: string) => void;
  expandedGroup?: GraphGroupDetailData | null;
  onExpandGroup?: (groupId: string) => void;
  onCollapseGroup?: (groupId: string) => void;
  expandedGroupIds?: Set<string>;
  onLoadNeighbors?: (entityId: string) => void;
  onClose?: () => void;
}

export function NodeInspectorPanel({
  node,
  nodes,
  links,
  onSelectNode,
  expandedGroup = null,
  onExpandGroup,
  onCollapseGroup,
  expandedGroupIds,
  onLoadNeighbors,
  onClose,
}: NodeInspectorPanelProps) {
  const navigate = useNavigate();
  const [copiedCypher, setCopiedCypher] = useState(false);
  const [memberFilter, setMemberFilter] = useState("");

  const entityId = node?.node_kind === "entity" ? node.id : null;
  const {
    data: entityDetail,
    isLoading: chunksLoading,
    error: chunksError,
  } = useEntityDetail(entityId);
  const chunks = entityDetail?.chunks ?? [];
  const relatedAnswers = entityDetail?.related_answers ?? [];

  const sortedFilteredMembers = useMemo(() => {
    if (!expandedGroup) return [];
    const q = memberFilter.trim().toLowerCase();
    const list = [...expandedGroup.nodes].sort(
      (a, b) => (b.weighted_degree ?? b.degree ?? 0) - (a.weighted_degree ?? a.degree ?? 0)
    );
    if (!q) return list;
    return list.filter(
      (m) => m.name.toLowerCase().includes(q) || m.type.toLowerCase().includes(q)
    );
  }, [expandedGroup, memberFilter]);

  if (!node && expandedGroup) {
    return (
      <div className="h-full flex flex-col bg-zinc-950 border-l border-zinc-800/80 select-none overflow-hidden text-xs">
        <div className="p-4 border-b border-zinc-800/80 bg-zinc-900/40 flex items-start justify-between gap-3 shrink-0">
          <div className="space-y-1.5 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-sm font-semibold text-zinc-100 truncate tracking-tight">
                {expandedGroup.label}
              </h2>
              <Badge variant="graph" className="text-[10px] uppercase font-mono">
                group
              </Badge>
            </div>
            <div className="flex items-center gap-2 text-[11px] text-zinc-400 font-mono tabular-nums">
              <span>{expandedGroup.shown_nodes} entities shown</span>
              {expandedGroup.truncated && <span>of {expandedGroup.total_nodes}</span>}
              <span>·</span>
              <span>{expandedGroup.links.length} intra-group edges</span>
            </div>
          </div>

          {onClose && (
            <button
              onClick={onClose}
              className="p-1 rounded text-zinc-500 hover:text-zinc-200 hover:bg-zinc-800 transition-colors cursor-pointer shrink-0"
              title="Close Inspector"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <div className="p-3 border-b border-zinc-800/70 shrink-0">
          <div className="relative">
            <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-zinc-500" />
            <input
              type="text"
              value={memberFilter}
              onChange={(e) => setMemberFilter(e.target.value)}
              placeholder={`Filter ${expandedGroup.shown_nodes} members...`}
              aria-label="Filter group members"
              className="w-full h-8 pl-8 pr-3 rounded-md bg-zinc-900 border border-zinc-800 text-xs text-zinc-200 placeholder:text-zinc-500 focus:outline-none focus:border-indigo-500/60"
            />
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-3 space-y-1.5">
          {sortedFilteredMembers.length === 0 ? (
            <div className="text-center py-8 text-zinc-500 font-mono text-[11px]">
              No group members match "{memberFilter}".
            </div>
          ) : (
            sortedFilteredMembers.map((member) => (
              <button
                key={member.id}
                type="button"
                onClick={() => onSelectNode(member.id)}
                className="w-full text-left p-2.5 rounded-lg border border-zinc-800/80 bg-zinc-900/40 hover:bg-zinc-800/60 hover:border-indigo-500/40 transition-colors flex items-center justify-between gap-2 cursor-pointer"
              >
                <div className="min-w-0">
                  <div className="text-zinc-100 font-medium truncate">{member.name}</div>
                  <div className="text-[10px] font-mono text-zinc-500">{member.type}</div>
                </div>
                <span className="text-[10px] font-mono text-amber-400 tabular-nums shrink-0">
                  deg {member.weighted_degree ?? member.degree ?? 0}
                </span>
              </button>
            ))
          )}
        </div>

        {onCollapseGroup && (
          <div className="p-4 border-t border-zinc-800/80 bg-zinc-900/40 shrink-0">
            <Button
              size="sm"
              onClick={() => onCollapseGroup(expandedGroup.group_id)}
              className="w-full h-8 text-xs bg-indigo-500 hover:bg-indigo-400 text-white font-semibold cursor-pointer"
            >
              <Minimize2 className="h-3.5 w-3.5 mr-1.5" />
              Collapse Group
            </Button>
          </div>
        )}
      </div>
    );
  }

  if (!node) {
    return (
      <div className="h-full flex flex-col items-center justify-center p-6 text-center text-zinc-500 select-none bg-zinc-950">
        <Compass className="h-10 w-10 text-zinc-700 mb-3 animate-pulse" />
        <h3 className="text-sm font-medium text-zinc-300">No Selection</h3>
        <p className="text-xs text-zinc-500 mt-1 max-w-xs leading-relaxed">
          Click a topic group bubble to expand its entities, or search for an entity to inspect its
          mentioning documents, related answers, and 1-hop neighbors.
        </p>
      </div>
    );
  }

  const outgoing = links.filter(
    (l) => l.source === node.id || (typeof l.source === "object" && (l.source as GraphNode).id === node.id)
  );
  const incoming = links.filter(
    (l) => l.target === node.id || (typeof l.target === "object" && (l.target as GraphNode).id === node.id)
  );

  const typeVariants: Record<string, "graph" | "vector" | "warning" | "success" | "secondary"> = {
    group: "graph",
    mechanism: "warning",
    database: "vector",
    person: "graph",
    team: "graph",
    service: "success",
    document: "vector",
    query: "warning",
    entity: "graph",
  };

  const handleCopyCypher = () => {
    const cypher = `MATCH (n {id: "${node.id}"})-[r]-(m)\nRETURN n, r, m LIMIT 50;`;
    navigator.clipboard.writeText(cypher);
    setCopiedCypher(true);
    toast.success("Copied Cypher query to clipboard");
    setTimeout(() => setCopiedCypher(false), 2000);
  };

  const handleAskAbout = (name: string) => {
    const question = `What do my documents say about ${name}?`;
    navigate(`/ask?q=${encodeURIComponent(question)}`);
  };

  const isGroup = node.node_kind === "group";
  const isGroupExpanded = Boolean(isGroup && expandedGroupIds?.has(node.id));

  return (
    <div className="h-full flex flex-col bg-zinc-950 border-l border-zinc-800/80 select-none overflow-hidden text-xs">
      {/* Header */}
      <div className="p-4 border-b border-zinc-800/80 bg-zinc-900/40 flex items-start justify-between gap-3 shrink-0">
        <div className="space-y-1.5 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-sm font-semibold text-zinc-100 truncate tracking-tight">
              {node.name}
            </h2>
            <Badge variant={typeVariants[node.type] || "secondary"} className="text-[10px] uppercase font-mono">
              {node.node_kind}
            </Badge>
            <Badge variant="outline" className="text-[10px] font-mono text-zinc-400">
              {node.type}
            </Badge>
          </div>
          <div className="flex items-center gap-2 text-[11px] text-zinc-400 font-mono">
            {isGroup ? (
              <span className="tabular-nums">{node.size ?? 0} member entities</span>
            ) : (
              <>
                <span className="truncate">{node.source_kind || "entity"}</span>
                <span>·</span>
                <span className="tabular-nums">Tier {node.tier}</span>
              </>
            )}
          </div>
        </div>

        {onClose && (
          <button
            onClick={onClose}
            className="p-1 rounded text-zinc-500 hover:text-zinc-200 hover:bg-zinc-800 transition-colors cursor-pointer shrink-0"
            title="Close Inspector"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>

      {/* Tabs */}
      <Tabs defaultValue="overview" className="flex-1 flex flex-col min-h-0">
        <div className="px-4 border-b border-zinc-800/80 bg-zinc-950 shrink-0 overflow-x-auto">
          <TabsList className="bg-transparent h-9 p-0 gap-4 border-0">
            <TabsTrigger
              value="overview"
              className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
            >
              Overview
            </TabsTrigger>
            {node.node_kind === "entity" && (
              <>
                <TabsTrigger
                  value="chunks"
                  className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
                >
                  Chunks ({chunks.length})
                </TabsTrigger>
                <TabsTrigger
                  value="answers"
                  className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
                >
                  Answers ({relatedAnswers.length})
                </TabsTrigger>
              </>
            )}
            <TabsTrigger
              value="relations"
              className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
            >
              Relations ({outgoing.length + incoming.length})
            </TabsTrigger>
            {!isGroup && expandedGroup && (
              <TabsTrigger
                value="members"
                className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
              >
                <Users className="h-3 w-3 mr-1" />
                Members ({expandedGroup.shown_nodes})
              </TabsTrigger>
            )}
            {!isGroup && (
              <TabsTrigger
                value="provenance"
                className="text-xs data-[state=active]:bg-transparent data-[state=active]:border-b-2 data-[state=active]:border-amber-400 data-[state=active]:text-amber-400 rounded-none px-0 pb-2"
              >
                Provenance
              </TabsTrigger>
            )}
          </TabsList>
        </div>

        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          {/* Tab: Overview */}
          <TabsContent value="overview" className="space-y-4 m-0">
            <div>
              <div className="text-[10px] font-mono uppercase text-zinc-500 font-semibold mb-1">
                Description
              </div>
              <p className="text-zinc-300 leading-relaxed text-xs bg-zinc-900/40 p-2.5 rounded-lg border border-zinc-800/60 select-text">
                {node.description}
              </p>
            </div>

            {isGroup && node.top_entities && node.top_entities.length > 0 && (
              <div className="space-y-2">
                <div className="text-[10px] font-mono uppercase text-zinc-500 font-semibold">
                  Top Entities in Group
                </div>
                <div className="space-y-1">
                  {node.top_entities.map((ent) => (
                    <div
                      key={ent.id}
                      onClick={() => onSelectNode(ent.id)}
                      className="p-2 rounded border border-zinc-800/80 bg-zinc-900/40 hover:bg-zinc-800/60 transition-colors flex items-center justify-between cursor-pointer"
                    >
                      <div className="min-w-0">
                        <div className="text-zinc-200 font-medium truncate">{ent.name}</div>
                        <div className="text-[10px] font-mono text-zinc-500">{ent.entity_type}</div>
                      </div>
                      <span className="text-[10px] font-mono text-amber-400 tabular-nums shrink-0">
                        wt {ent.weighted_degree.toFixed(1)}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            <div className="p-3 rounded-lg border border-zinc-800 bg-zinc-900/40 space-y-2">
              <div className="flex justify-between items-center text-[11px]">
                <span className="font-mono text-zinc-400">{isGroup ? "Members" : "Graph Degree"}</span>
                <span className="font-mono font-semibold text-amber-400 tabular-nums">
                  {isGroup ? node.size ?? 0 : node.degree ?? 0}
                </span>
              </div>
              {node.group_id && !isGroup && (
                <div className="flex justify-between items-center text-[11px] pt-1 border-t border-zinc-800/60">
                  <span className="font-mono text-zinc-400">Community</span>
                  <span className="font-mono text-indigo-300">{node.group_id}</span>
                </div>
              )}
            </div>

            <div className="grid grid-cols-2 gap-2 text-center font-mono">
              <div className="p-2 rounded border border-zinc-800 bg-zinc-900/30">
                <div className="text-zinc-400 text-[10px]">Outgoing Edges</div>
                <div className="text-base font-semibold text-zinc-100 tabular-nums">{outgoing.length}</div>
              </div>
              <div className="p-2 rounded border border-zinc-800 bg-zinc-900/30">
                <div className="text-zinc-400 text-[10px]">Incoming Edges</div>
                <div className="text-base font-semibold text-zinc-100 tabular-nums">{incoming.length}</div>
              </div>
            </div>
          </TabsContent>

          {/* Tab: Chunks mentioning entity */}
          <TabsContent value="chunks" className="space-y-3 m-0">
            <div className="flex items-center gap-1.5 text-[10px] font-mono uppercase text-zinc-500">
              <FileText className="h-3 w-3" /> Mentioning Documents & Chunks
            </div>
            {chunksLoading && <p className="text-zinc-500">Loading chunk texts…</p>}
            {chunksError && (
              <p className="text-rose-400">Failed to load chunk texts: {String(chunksError)}</p>
            )}
            {!chunksLoading && !chunksError && chunks.length === 0 && (
              <p className="text-zinc-500">No permitted chunks mention this entity.</p>
            )}
            {chunks.map((chunk) => (
              <div
                key={chunk.chunk_id}
                className="p-3 rounded-lg border border-zinc-800 bg-zinc-900/40 space-y-2 select-text"
              >
                <div className="flex items-center justify-between gap-2 font-mono text-[10px]">
                  <span className="text-sky-400 truncate">{chunk.title || chunk.doc_id || "Untitled"}</span>
                  <span className="text-zinc-500 shrink-0">×{chunk.mention_count}</span>
                </div>
                <p className="text-zinc-300 leading-relaxed whitespace-pre-wrap">{chunk.text}</p>
                <div className="font-mono text-[10px] text-zinc-500 flex flex-wrap gap-2">
                  <span>{chunk.chunk_id}</span>
                  <span>·</span>
                  <span>{chunk.source_kind || "unknown source"}</span>
                </div>
              </div>
            ))}
          </TabsContent>

          {/* Tab: Related Past Answers */}
          <TabsContent value="answers" className="space-y-3 m-0">
            <div className="flex items-center gap-1.5 text-[10px] font-mono uppercase text-zinc-500">
              <MessageSquare className="h-3 w-3" /> Related Past Answers
            </div>
            {chunksLoading && <p className="text-zinc-500">Loading related answers…</p>}
            {!chunksLoading && relatedAnswers.length === 0 && (
              <p className="text-zinc-500">No permitted past answers reference this entity yet.</p>
            )}
            {relatedAnswers.map((ans) => (
              <div
                key={ans.answer_id}
                className="p-3 rounded-lg border border-zinc-800 bg-zinc-900/40 space-y-2 select-text"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-zinc-200 font-medium truncate">{ans.query}</span>
                  <Badge variant="outline" className="font-mono text-[10px] text-amber-400 shrink-0">
                    {ans.source}
                  </Badge>
                </div>
                <p className="text-zinc-300 leading-relaxed line-clamp-4 whitespace-pre-wrap">
                  {ans.answer}
                </p>
                <div className="flex items-center justify-between font-mono text-[10px] text-zinc-500">
                  <span>Score {ans.top_score.toFixed(3)}</span>
                  <button
                    type="button"
                    onClick={() => navigate(`/ask?q=${encodeURIComponent(ans.query)}`)}
                    className="text-amber-400 hover:text-amber-300 cursor-pointer"
                  >
                    Re-open in Ask →
                  </button>
                </div>
              </div>
            ))}
          </TabsContent>

          {/* Tab: Relations */}
          <TabsContent value="relations" className="space-y-4 m-0">
            {outgoing.length === 0 && incoming.length === 0 && (
              <p className="text-zinc-500">No visible edges attached to this node yet.</p>
            )}
            {outgoing.length > 0 && (
              <div className="space-y-1.5">
                <div className="text-[10px] font-mono uppercase text-zinc-500 font-semibold">
                  Outgoing Connections ({outgoing.length})
                </div>
                <div className="space-y-1">
                  {outgoing.map((l, idx) => {
                    const tgtId = typeof l.target === "object" ? (l.target as GraphNode).id : l.target;
                    const tgtNode = nodes.find((n) => n.id === tgtId);
                    const w = l.weight ?? l.count;
                    return (
                      <div
                        key={idx}
                        onClick={() => onSelectNode(tgtId)}
                        className="p-2 rounded border border-zinc-800/80 bg-zinc-900/40 hover:bg-zinc-800/60 hover:border-zinc-700 transition-colors flex items-center justify-between cursor-pointer group"
                      >
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="text-[10px] font-mono text-amber-400 font-semibold">
                            {l.relation}
                            {w != null ? ` (${w})` : ""}
                          </span>
                          <span className="text-zinc-500">→</span>
                          <span className="text-zinc-200 group-hover:text-amber-300 font-medium truncate">
                            {tgtNode?.name || tgtId}
                          </span>
                        </div>
                        <ArrowRight className="h-3 w-3 text-zinc-500 group-hover:text-zinc-300 shrink-0" />
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {incoming.length > 0 && (
              <div className="space-y-1.5">
                <div className="text-[10px] font-mono uppercase text-zinc-500 font-semibold">
                  Incoming Connections ({incoming.length})
                </div>
                <div className="space-y-1">
                  {incoming.map((l, idx) => {
                    const srcId = typeof l.source === "object" ? (l.source as GraphNode).id : l.source;
                    const srcNode = nodes.find((n) => n.id === srcId);
                    const w = l.weight ?? l.count;
                    return (
                      <div
                        key={idx}
                        onClick={() => onSelectNode(srcId)}
                        className="p-2 rounded border border-zinc-800/80 bg-zinc-900/40 hover:bg-zinc-800/60 hover:border-zinc-700 transition-colors flex items-center justify-between cursor-pointer group"
                      >
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="text-zinc-200 group-hover:text-amber-300 font-medium truncate">
                            {srcNode?.name || srcId}
                          </span>
                          <span className="text-zinc-500">→</span>
                          <span className="text-[10px] font-mono text-zinc-400">
                            {l.relation}
                            {w != null ? ` (${w})` : ""}
                          </span>
                        </div>
                        <ArrowRight className="h-3 w-3 text-zinc-500 group-hover:text-zinc-300 shrink-0" />
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </TabsContent>

          {/* Tab: Group Members */}
          {!isGroup && expandedGroup && (
            <TabsContent value="members" className="space-y-2.5 m-0">
              <div className="relative">
                <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-zinc-500" />
                <input
                  type="text"
                  value={memberFilter}
                  onChange={(e) => setMemberFilter(e.target.value)}
                  placeholder={`Filter ${expandedGroup.shown_nodes} group members...`}
                  aria-label="Filter group members"
                  className="w-full h-8 pl-8 pr-3 rounded-md bg-zinc-900 border border-zinc-800 text-xs text-zinc-200 placeholder:text-zinc-500 focus:outline-none focus:border-indigo-500/60"
                />
              </div>
              <div className="space-y-1.5">
                {sortedFilteredMembers.map((member) => (
                  <button
                    key={member.id}
                    type="button"
                    onClick={() => onSelectNode(member.id)}
                    className={`w-full text-left p-2 rounded border transition-colors flex items-center justify-between gap-2 cursor-pointer ${
                      member.id === node.id
                        ? "border-amber-500/50 bg-amber-500/10"
                        : "border-zinc-800/80 bg-zinc-900/40 hover:bg-zinc-800/60"
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="text-zinc-200 font-medium truncate">{member.name}</div>
                      <div className="text-[10px] font-mono text-zinc-500">{member.type}</div>
                    </div>
                    <span className="text-[10px] font-mono text-amber-400 tabular-nums shrink-0">
                      deg {member.weighted_degree ?? member.degree ?? 0}
                    </span>
                  </button>
                ))}
              </div>
            </TabsContent>
          )}

          {/* Tab: Provenance */}
          {!isGroup && (
            <TabsContent value="provenance" className="space-y-3 m-0">
              <div className="p-3 rounded-lg border border-zinc-800 bg-zinc-900/40 space-y-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-zinc-400">Confidence Tier</span>
                  <Badge
                    variant="outline"
                    className={`font-mono text-[10px] ${
                      node.tier === 1
                        ? "border-sky-400/40 text-sky-400 bg-sky-400/10"
                        : node.tier === 2
                        ? "border-emerald-400/40 text-emerald-400 bg-emerald-400/10"
                        : "border-amber-400/40 text-amber-400 bg-amber-400/10"
                    }`}
                  >
                    Tier {node.tier || 1}: {node.tier === 1 ? "Authoritative" : node.tier === 2 ? "Derived" : "Inferred"}
                  </Badge>
                </div>
                <div className="flex items-center justify-between py-1 border-t border-zinc-800/60">
                  <span className="text-zinc-400">Source Kind</span>
                  <span className="font-mono text-zinc-200">{node.source_kind || "entity"}</span>
                </div>
                <div className="flex items-center justify-between py-1 border-t border-zinc-800/60">
                  <span className="text-zinc-400">Node Kind</span>
                  <span className="font-mono text-zinc-200">{node.node_kind}</span>
                </div>
                {node.aliases && node.aliases.length > 0 && (
                  <div className="pt-1 border-t border-zinc-800/60">
                    <div className="text-zinc-400 mb-1">Aliases</div>
                    <div className="font-mono text-[10px] text-zinc-300">{node.aliases.join(", ")}</div>
                  </div>
                )}
              </div>
            </TabsContent>
          )}
        </div>
      </Tabs>

      {/* Bottom Actions Bar */}
      <div className="p-4 border-t border-zinc-800/80 bg-zinc-900/40 space-y-2 shrink-0">
        {node.node_kind === "entity" && (
          <Button
            size="sm"
            onClick={() => handleAskAbout(node.name)}
            className="w-full h-8 text-xs bg-amber-500 hover:bg-amber-400 text-zinc-950 font-semibold cursor-pointer"
          >
            <MessageSquare className="h-3.5 w-3.5 mr-1.5" />
            Ask about this
          </Button>
        )}

        {isGroup && (
          <Button
            size="sm"
            onClick={() =>
              isGroupExpanded ? onCollapseGroup?.(node.id) : onExpandGroup?.(node.id)
            }
            className="w-full h-8 text-xs bg-indigo-500 hover:bg-indigo-400 text-white font-semibold cursor-pointer"
          >
            {isGroupExpanded ? (
              <>
                <Minimize2 className="h-3.5 w-3.5 mr-1.5" />
                Collapse Group
              </>
            ) : (
              <>
                <Maximize2 className="h-3.5 w-3.5 mr-1.5" />
                Expand Group
              </>
            )}
          </Button>
        )}

        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={handleCopyCypher}
            className="flex-1 h-7 text-[11px] font-mono border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-zinc-300 cursor-pointer"
          >
            {copiedCypher ? <Check className="h-3 w-3 mr-1 text-emerald-400" /> : <Copy className="h-3 w-3 mr-1" />}
            Copy Cypher
          </Button>

          {node.node_kind === "entity" && onLoadNeighbors && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => onLoadNeighbors(node.id)}
              className="h-7 text-[11px] font-mono border-zinc-800 bg-zinc-900 hover:bg-zinc-800 text-zinc-300 cursor-pointer"
              title="Show 1-hop neighbors"
            >
              <Layers className="h-3 w-3 mr-1" />
              1-hop
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
