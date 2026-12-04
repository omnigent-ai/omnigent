import { describe, expect, it } from "vitest";
import { factorySearchRanges } from "./factorySearchMatch";

describe("Factory search highlighting", () => {
  it.each([
    ["strasse", "Straße outage", [{ start: 0, end: 6 }]],
    ["#123", "Track #123 not 123", [{ start: 6, end: 10 }]],
    ["cafe", "Café then cafe", [{ start: 10, end: 14 }]],
  ])("uses the server's case fold for %s", (query, text, ranges) => {
    expect(factorySearchRanges(query, text)).toEqual(ranges);
  });

  it("uses Python whitespace rather than JavaScript whitespace", () => {
    expect(factorySearchRanges("alpha\u0085beta", "alpha beta")).toEqual([
      { start: 0, end: 5 },
      { start: 6, end: 10 },
    ]);
    expect(factorySearchRanges("alpha\ufeffbeta", "alpha beta")).toEqual([]);
  });

  it("pins Unicode 15 folds rather than using the browser's casing tables", () => {
    expect(factorySearchRanges("\u0264", "\ua7cb \u0264")).toEqual([{ start: 2, end: 3 }]);
    expect(factorySearchRanges("\u10d0", "\u1c90")).toEqual([{ start: 0, end: 1 }]);
  });

  it("preserves source offsets after case-fold expansions and supplementary characters", () => {
    expect(factorySearchRanges("strasse", "😀Straße")).toEqual([{ start: 2, end: 8 }]);
    expect(factorySearchRanges("x", "ß😀x")).toEqual([{ start: 3, end: 4 }]);
    expect(factorySearchRanges("𐐨", "𐐀")).toEqual([{ start: 0, end: 2 }]);
  });
});
