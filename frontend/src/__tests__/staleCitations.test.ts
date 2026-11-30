import { describe, expect, it } from "vitest";
import { citationsForVersion } from "../lib/citations";

interface Citation {
  chunk_id: string;
  doc_id: string;
}

const current: Citation[] = [{ chunk_id: "chk_new", doc_id: "doc_new" }];
const previous: Citation[] = [{ chunk_id: "chk_old", doc_id: "doc_old" }];

const message = {
  citations: current,
  generations: [
    { generation_id: "gen-1", content: "older answer", citations: previous },
    { generation_id: "gen-2", content: "newer answer", citations: [] },
  ],
};

describe("generation-scoped citations", () => {
  it("shows current citations for the newest version", () => {
    expect(citationsForVersion(message, 0)).toEqual(current);
  });

  it("shows the selected generation's citations, not the newest answer's", () => {
    expect(citationsForVersion(message, 1)).toEqual(previous);
  });

  it("does not show newer citations when the selected generation has none", () => {
    expect(citationsForVersion(message, 2)).toEqual([]);
  });

  it("returns an empty list without an answer", () => {
    expect(citationsForVersion(null, 1)).toEqual([]);
  });
});
