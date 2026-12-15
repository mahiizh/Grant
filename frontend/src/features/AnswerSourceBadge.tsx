import { Badge } from "../components/ui/badge";

type AnswerSourceKind = "docs" | "unverified";

const SOURCE_META: Record<AnswerSourceKind, { label: string; className: string }> = {
  docs: {
    label: "Docs",
    className: "border-sky-500/30 bg-sky-500/10 text-sky-300",
  },
  unverified: {
    label: "Unverified",
    className: "border-amber-500/30 bg-amber-500/10 text-amber-300",
  },
};

export function AnswerSourceBadge({
  sourceKind,
}: {
  sourceKind?: string | null;
}) {
  const kind: AnswerSourceKind = sourceKind === "unverified" ? "unverified" : "docs";
  const meta = SOURCE_META[kind];

  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <Badge variant="outline" className={`text-[10px] font-mono uppercase ${meta.className}`}>
        {meta.label}
      </Badge>
    </div>
  );
}
