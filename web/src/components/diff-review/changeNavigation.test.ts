// Where the Diffs review's change and file steps go, from the reader's place.
import { parsePatchFiles } from "@pierre/diffs";
import { describe, expect, it } from "vitest";
import {
  adjacentChangeStop,
  adjacentFile,
  fileChangeStops,
  reviewChangeStops,
  type ChangeStop,
} from "./changeNavigation";
import type { DiffReviewFile } from "./diffReviewModel";
import type { DiffReviewContent } from "./reviewItems";

const patch = (path: string, ...hunks: string[][]) =>
  parsePatchFiles(
    [`diff --git a/${path} b/${path}`, `--- a/${path}`, `+++ b/${path}`, ...hunks.flat(), ""].join(
      "\n",
    ),
  )[0]!.files[0]!;

const file = (path: string, overrides: Partial<DiffReviewFile> = {}): DiffReviewFile => ({
  path,
  change: "modified",
  additions: null,
  deletions: null,
  language: "TypeScript",
  isBinary: false,
  isTest: false,
  isGenerated: false,
  ...overrides,
});

// Old lines 1-9; new lines 1-10: line 3 replaced, a line added after 5, line 8 removed.
const edited = patch("a.ts", [
  "@@ -1,9 +1,10 @@",
  " one",
  " two",
  "-three",
  "+THREE",
  " four",
  " five",
  "+five and a half",
  " six",
  " seven",
  "-eight",
  " nine",
]);

describe("fileChangeStops", () => {
  it("stops at each block's first row: its first deleted line, else its first added one", () => {
    expect(fileChangeStops("a.ts", edited)).toEqual([
      { path: "a.ts", line: 3, side: "deletions", currentLine: 3 },
      { path: "a.ts", line: 6, side: "additions", currentLine: 6 },
      { path: "a.ts", line: 8, side: "deletions", currentLine: 9 },
    ]);
  });

  it("numbers blocks across hunks, including a side with no lines in its hunk", () => {
    const zeroContext = patch(
      "b.ts",
      ["@@ -5,0 +6,2 @@", "+new", "+newer"],
      ["@@ -20,1 +21,0 @@", "-gone"],
    );
    expect(fileChangeStops("b.ts", zeroContext)).toEqual([
      { path: "b.ts", line: 6, side: "additions", currentLine: 6 },
      { path: "b.ts", line: 20, side: "deletions", currentLine: 22 },
    ]);
  });
});

describe("reviewChangeStops", () => {
  const ready = (fileDiff: ReturnType<typeof patch>): DiffReviewContent => ({
    status: "ready",
    fileDiff,
  });

  it("lists every block in file order, and a header for a file with none to step through", () => {
    const files = [
      file("a.ts"),
      file("image.png", { isBinary: true }),
      file("loading.ts"),
      file("folded.ts"),
      file("c.ts"),
    ];
    const contents = new Map<string, DiffReviewContent>([
      ["a.ts", ready(edited)],
      ["loading.ts", { status: "loading" }],
      ["folded.ts", ready(patch("folded.ts", ["@@ -1,1 +1,1 @@", "-old", "+new"]))],
      ["c.ts", ready(patch("c.ts", ["@@ -1,1 +1,1 @@", "-old", "+new"]))],
    ]);
    const stops = reviewChangeStops(files, contents, (path) => path === "folded.ts");
    expect(stops.map((stop) => [stop.path, stop.line])).toEqual([
      ["a.ts", 3],
      ["a.ts", 6],
      ["a.ts", 8],
      ["image.png", undefined],
      ["loading.ts", undefined],
      ["folded.ts", undefined],
      ["c.ts", 1],
    ]);
  });
});

describe("adjacentChangeStop", () => {
  const stops: ChangeStop[] = [
    { path: "a.ts", line: 3, side: "deletions", currentLine: 3 },
    { path: "a.ts", line: 6, side: "additions", currentLine: 6 },
    { path: "b.png", currentLine: 0 },
    { path: "c.ts", line: 4, side: "additions", currentLine: 4 },
  ];
  const order = new Map([
    ["a.ts", 0],
    ["b.png", 1],
    ["c.ts", 2],
  ]);
  const next = (from?: { path: string; line?: number }) =>
    adjacentChangeStop(stops, from, 1, order);
  const previous = (from?: { path: string; line?: number }) =>
    adjacentChangeStop(stops, from, -1, order);

  it("steps to the block after or before a line", () => {
    expect(next({ path: "a.ts", line: 3 })).toEqual({ stop: stops[1], wrapped: false });
    expect(next({ path: "a.ts", line: 1 })).toEqual({ stop: stops[0], wrapped: false });
    expect(previous({ path: "a.ts", line: 6 })).toEqual({ stop: stops[0], wrapped: false });
  });

  it("crosses files, stopping at a header-only file", () => {
    expect(next({ path: "a.ts", line: 6 })).toEqual({ stop: stops[2], wrapped: false });
    expect(next({ path: "b.png", line: 0 })).toEqual({ stop: stops[3], wrapped: false });
    expect(previous({ path: "c.ts", line: 4 })).toEqual({ stop: stops[2], wrapped: false });
  });

  it("counts a file's top, without a line, as before its first block", () => {
    expect(next({ path: "c.ts" })).toEqual({ stop: stops[3], wrapped: false });
    expect(previous({ path: "c.ts" })).toEqual({ stop: stops[2], wrapped: false });
  });

  it("wraps past either end and says so, and starts at an end without a known place", () => {
    expect(next({ path: "c.ts", line: 4 })).toEqual({ stop: stops[0], wrapped: true });
    expect(previous({ path: "a.ts", line: 3 })).toEqual({ stop: stops[3], wrapped: true });
    expect(next(undefined)).toEqual({ stop: stops[0], wrapped: false });
    expect(previous({ path: "gone.ts", line: 2 })).toEqual({ stop: stops[3], wrapped: false });
    expect(adjacentChangeStop([], undefined, 1, order)).toBeUndefined();
  });
});

describe("adjacentFile", () => {
  const paths = ["a.ts", "b.ts", "c.ts"];

  it("steps to the next or previous file, wrapping, from an end without a current file", () => {
    expect(adjacentFile(paths, "a.ts", 1)).toBe("b.ts");
    expect(adjacentFile(paths, "a.ts", -1)).toBe("c.ts");
    expect(adjacentFile(paths, "c.ts", 1)).toBe("a.ts");
    expect(adjacentFile(paths, null, 1)).toBe("a.ts");
    expect(adjacentFile(paths, "gone.ts", -1)).toBe("c.ts");
    expect(adjacentFile([], "a.ts", 1)).toBeUndefined();
  });
});
