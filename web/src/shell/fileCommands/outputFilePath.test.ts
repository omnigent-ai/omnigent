// Guards which plain-output text reads as a file path for Copy path, and which keeps the native menu.
import { describe, expect, it } from "vitest";
import { isOutputFilePath, outputFilePathAtOffset, outputFilePathsInLine } from "./outputFilePath";

describe("outputFilePathAtOffset", () => {
  it.each([
    ["See src/main.ts for details", "src/main.ts"],
    ["Wrote /tmp/output.txt.", "/tmp/output.txt"],
    ["At (docs/notes.md:12:4), continue", "docs/notes.md:12:4"],
    ['{"path":"src/main.ts"}', "src/main.ts"],
    ["Read ~/project/README.md", "~/project/README.md"],
    ["Check README.md:3", "README.md:3"],
    ["Set .gitignore", ".gitignore"],
    ['Wrote "/tmp/Design Notes.md" successfully', "/tmp/Design Notes.md"],
    ["Read 'docs/Design Notes.md:12'", "docs/Design Notes.md:12"],
    // An apostrophe earlier in the line doesn't pair with the path's opening quote.
    ["It's in 'docs/Design Notes.md' now", "docs/Design Notes.md"],
    // A sentence's closing mark isn't part of an unquoted path.
    ["Can you check /var/log/app.log?", "/var/log/app.log"],
    ["Saved to /tmp/report.pdf!", "/tmp/report.pdf"],
  ])("recognizes a path in %s", (text, path) => {
    const start = text.indexOf(path);
    expect(outputFilePathAtOffset(text, start + 1)).toBe(path);
    expect(outputFilePathAtOffset(text, start + path.length)).toBe(path);
  });

  it.each([
    "https://example.test/docs/main.ts",
    "useState",
    "running",
    "123.456",
    "",
    // Prose that only looks like a path: no file name, or a bare name without a position.
    "and/or",
    "1/2",
    "acme/app",
    "/clear",
    "Node.js",
    "example.com",
    "e.g.",
    "README.md",
    ".NET",
  ])("leaves %s alone", (text) => {
    expect(outputFilePathAtOffset(text, Math.floor(text.length / 2))).toBeNull();
  });

  it("uses the path under the pointer when output has several paths", () => {
    const text = "src/first.ts src/second.ts";
    expect(outputFilePathAtOffset(text, text.indexOf("second"))).toBe("src/second.ts");
    expect(outputFilePathAtOffset(text, -1)).toBeNull();
    expect(outputFilePathAtOffset(text, text.length + 1)).toBeNull();
  });

  it.each([
    ['{"error": "/home/u/x.txt: permission denied"}', "x.txt", "/home/u/x.txt"],
    ['{"error": "/home/u/x.txt: permission denied"}', "permission", null],
    ['"/tmp/out.txt was written"', "out.txt", "/tmp/out.txt"],
    ['"/tmp/out.txt was written"', "written", null],
  ])("in the quoted message %s, the pointer on %s copies %s", (text, word, expected) => {
    expect(outputFilePathAtOffset(text, text.indexOf(word) + 1)).toBe(expected);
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

  it("leaves a URL alone at every offset", () => {
    const text = "https://example.test/project/pull/123";
    for (let offset = 0; offset <= text.length; offset++) {
      expect(outputFilePathAtOffset(text, offset)).toBeNull();
    }
  });
});

describe("isOutputFilePath", () => {
  it.each([
    ["/review:post https://example.test/project/pull/123", false],
    ["/tmp/notes.md https://example.test/project/pull/123", false],
    ["docs/notes.md https://example.test/project/pull/123", false],
    ["/report:final", false],
    ["/tmp/Design Notes.md:12:4", true],
    ["/tmp/name:part.ts", true],
    ["/report:final.ts", true],
    ["/notes.md:12", true],
    // Commands and messages after an absolute path aren't part of it.
    ["/usr/bin/env python3", false],
    ["/opt/app/bin/server --port 8080", false],
    ["/home/u/x.txt: permission denied", false],
    ["/tmp/out.txt was written", false],
    // A command's last argument or a list's last item can look like a file name.
    ["/usr/bin/python3 script.py", false],
    ["/usr/bin/env python3 main.py", false],
    ["/opt/app/bin/server --config app.yaml", false],
    ["/bin/sh -c ./run.sh", false],
    ["/tmp/a.txt and /tmp/b.txt", false],
    // Names with spaces stay paths.
    ["/tmp/Design Notes.md", true],
    ["docs/Design Notes.md:12", true],
    ["/Users/me/My Project/src/app.ts", true],
  ])("recognizes %s as a path: %s", (text, expected) => {
    expect(isOutputFilePath(text)).toBe(expected);
  });
});

describe("outputFilePathsInLine", () => {
  /** Each match's citation, which starts with the text at the offsets it claims. */
  function citations(line: string): string[] {
    return outputFilePathsInLine(line).map(({ start, end, citation }) => {
      expect(citation.startsWith(line.slice(start, end))).toBe(true);
      return citation;
    });
  }

  it.each([
    ["src/app.ts:12:5: error TS2304: Cannot find name", ["src/app.ts:12:5"]],
    ["src/app.ts:42:const value = 1;", ["src/app.ts:42"]],
    ["M  web/src/a.tsx\tweb/src/b.tsx", ["web/src/a.tsx", "web/src/b.tsx"]],
    ["  ./scripts/check.sh:3 failed", ["./scripts/check.sh:3"]],
    ["Wrote /home/u/ws/out/report.md.", ["/home/u/ws/out/report.md"]],
    ['  File "/home/u/ws/My Tools/run.py", line 7, in main', ["/home/u/ws/My Tools/run.py:7"]],
    ["can't open 'docs/Design Notes.md': not found", ["docs/Design Notes.md"]],
    ["see https://example.com/docs/a.md and/or 1/2", []],
    // git diff headers drop their a/ and b/ side prefixes; other lines keep them.
    ["diff --git a/src/app.ts b/src/app.ts", ["src/app.ts", "src/app.ts"]],
    ["--- a/src/app.ts", ["src/app.ts"]],
    ["+++ b/src/app.ts", ["src/app.ts"]],
    [
      'diff --git "a/docs/Design Notes.md" "b/docs/Design Notes.md"',
      ["docs/Design Notes.md", "docs/Design Notes.md"],
    ],
    ["--- /dev/null", []],
    ["see a/b.txt", ["a/b.txt"]],
  ])("finds the paths in %j", (line, expected) => {
    expect(citations(line)).toEqual(expected);
  });

  it("reports the offsets of the path itself, without a traceback's line", () => {
    const line = '  File "lib/run.py", line 7';
    const [match] = outputFilePathsInLine(line);
    expect(line.slice(match.start, match.end)).toBe("lib/run.py");
    expect(match.citation).toBe("lib/run.py:7");
  });
});
