import { useEffect, useState } from "react";
import {
  CommandDialog,
  CommandInput,
  CommandList,
  CommandEmpty,
  CommandGroup,
  CommandItem,
} from "../components/ui/command";
import { Badge } from "../components/ui/badge";
import { Network, Database, Zap, Users, ArrowRight, Layers } from "lucide-react";
import { useGraphGroups, useGraphSearch } from "../lib/api/hooks/useGraph";

export interface CommandMenuProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSelectEntity: (entityId: string, groupId?: string) => void;
  onSelectGroup: (groupId?: string) => void;
}

export function CommandMenu({
  open,
  onOpenChange,
  onSelectEntity,
  onSelectGroup,
}: CommandMenuProps) {
  const [query, setQuery] = useState("");
  const { data: searchResults = [], isFetching } = useGraphSearch(open ? query : "");
  const { data: groupsData } = useGraphGroups();

  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      if (e.key === "k" && (e.metaKey || e.ctrlKey)) {
        e.preventDefault();
        onOpenChange(!open);
      }
    };

    document.addEventListener("keydown", down);
    return () => document.removeEventListener("keydown", down);
  }, [open, onOpenChange]);

  const getIcon = (type: string) => {
    switch (type) {
      case "database":
        return <Database className="h-4 w-4 text-sky-400" />;
      case "mechanism":
        return <Zap className="h-4 w-4 text-amber-400" />;
      case "person":
      case "team":
        return <Users className="h-4 w-4 text-purple-400" />;
      default:
        return <Network className="h-4 w-4 text-emerald-400" />;
    }
  };

  return (
    <CommandDialog open={open} onOpenChange={onOpenChange}>
      <CommandInput
        value={query}
        onValueChange={setQuery}
        placeholder="Search visible graph entities or jump to a topic group..."
      />
      <CommandList>
        <CommandEmpty>
          {isFetching ? "Searching visible entities..." : "No matching entities or groups found."}
        </CommandEmpty>

        <CommandGroup heading="Navigation">
          <CommandItem
            value="graph explorer knowledge communities"
            onSelect={() => {
              onSelectGroup();
              onOpenChange(false);
            }}
            className="flex items-center justify-between"
          >
            <div className="flex items-center gap-2.5">
              <Network className="h-4 w-4 text-amber-400" />
              <span className="font-medium text-xs text-zinc-100">Open Graph Explorer</span>
            </div>
            <ArrowRight className="h-3 w-3 text-zinc-600" />
          </CommandItem>
        </CommandGroup>

        {query.trim().length > 0 && searchResults.length > 0 && (
          <CommandGroup heading="Matching Entities">
            {searchResults.map((hit) => (
              <CommandItem
                key={hit.entity_id}
                value={`${hit.name} ${hit.entity_type} ${hit.group_label}`}
                onSelect={() => {
                  onSelectEntity(hit.entity_id, hit.group_id);
                  onOpenChange(false);
                }}
                className="flex items-center justify-between"
              >
                <div className="flex items-center gap-2.5 truncate">
                  {getIcon(hit.entity_type)}
                  <span className="font-medium text-xs text-zinc-100">{hit.name}</span>
                  <span className="text-[11px] text-zinc-500 truncate max-w-[180px]">
                    in {hit.group_label}
                  </span>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <Badge variant="outline" className="text-[9px] uppercase font-mono py-0 px-1.5">
                    {hit.entity_type}
                  </Badge>
                  <ArrowRight className="h-3 w-3 text-zinc-600" />
                </div>
              </CommandItem>
            ))}
          </CommandGroup>
        )}

        {(groupsData?.groups?.length ?? 0) > 0 && (
          <CommandGroup heading="Topic Groups">
            {groupsData?.groups.slice(0, 12).map((group) => (
              <CommandItem
                key={group.group_id}
                value={`${group.label} group community ${group.top_entities.map((e) => e.name).join(" ")}`}
                onSelect={() => {
                  onSelectGroup(group.group_id);
                  onOpenChange(false);
                }}
                className="flex items-center justify-between"
              >
                <div className="flex items-center gap-2.5 truncate">
                  <Layers className="h-4 w-4 text-indigo-400" />
                  <span className="font-medium text-xs text-zinc-100">{group.label}</span>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <Badge variant="outline" className="text-[9px] font-mono py-0 px-1.5 text-indigo-300">
                    {group.size} entities
                  </Badge>
                  <ArrowRight className="h-3 w-3 text-zinc-600" />
                </div>
              </CommandItem>
            ))}
          </CommandGroup>
        )}
      </CommandList>
    </CommandDialog>
  );
}
