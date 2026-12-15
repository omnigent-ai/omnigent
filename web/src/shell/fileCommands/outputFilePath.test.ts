import { describe, expect, it } from "vitest";
import { outputFilePathAtOffset } from "./outputFilePath";

describe("outputFilePathAtOffset", () => {
  it.each([
    ["See src/main.ts for details", "src/main.ts"],
    ["Wrote /tmp/output.txt.", "/tmp/output.txt"],
    ["At (docs/notes.md:12:4), continue", "docs/notes.md:12:4"],
    ['{"path":"src/main.ts"}', "src/main.ts"],
    ["Read ~/project/README.md", "~/project/README.md"],
    ["Check README.md", "README.md"],
    ["Set .gitignore", ".gitignore"],
    ['Wrote "/tmp/Design Notes.md" successfully', "/tmp/Design Notes.md"],
    ["Read 'docs/Design Notes.md:12'", "docs/Design Notes.md:12"],
  ])("recognizes a path in %s", (text, path) => {
    const start = text.indexOf(path);
    expect(outputFilePathAtOffset(text, start + 1)).toBe(path);
    expect(outputFilePathAtOffset(text, start + path.length)).toBe(path);
  });

  it.each(["https://example.test/docs/main.ts", "useState", "running", "123.456", ""])(
    "leaves %s alone",
    (text) => {
      expect(outputFilePathAtOffset(text, Math.floor(text.length / 2))).toBeNull();
    },
  );

  it("uses the path under the pointer when output has several paths", () => {
    const text = "src/first.ts src/second.ts";
    expect(outputFilePathAtOffset(text, text.indexOf("second"))).toBe("src/second.ts");
    expect(outputFilePathAtOffset(text, -1)).toBeNull();
    expect(outputFilePathAtOffset(text, text.length + 1)).toBeNull();
  });

  it("recognizes a quoted path when the pointer is on its last word", () => {
    const text = 'Created "/tmp/Design Notes.md"';
    expect(outputFilePathAtOffset(text, text.indexOf("Notes"))).toBe("/tmp/Design Notes.md");
  });

  it.each([
    ["src/main.ts:12:matched", "src/main.ts:12"],
    ["src/main.ts:12:4:error", "src/main.ts:12:4"],
    ["src/main.ts:12:matched:4", "src/main.ts:12"],
    ["src/main.ts:12:123matches", "src/main.ts:12"],
    ["src/main.ts:12:4:123", "src/main.ts:12:4"],
    ["src/main.ts:12-18:matched", "src/main.ts:12-18"],
  ])("keeps diagnostic text out of %s", (text, citation) => {
    expect(outputFilePathAtOffset(text, text.indexOf("main"))).toBe(citation);
    expect(outputFilePathAtOffset(text, citation.length)).toBe(citation);
  });

  it("leaves diagnostic match text under the pointer alone", () => {
    const text = "src/main.ts:12:matched";
    expect(outputFilePathAtOffset(text, text.indexOf("matched") + 1)).toBeNull();
  });

  it.each(["src/main.ts:12:4", "src/main.ts:12", "src/main.ts:12-18", "src/name:part.ts"])(
    "preserves the existing path or citation %s",
    (text) => expect(outputFilePathAtOffset(text, 4)).toBe(text),
  );

  it("preserves a quoted filename containing numeric colon fields", () => {
    const text = 'Read "src/report:2024:final.ts"';
    expect(outputFilePathAtOffset(text, text.indexOf("final"))).toBe("src/report:2024:final.ts");
  });
});
