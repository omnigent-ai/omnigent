// The shapes here come from Claude Code and Codex replies and their system
// prompts' file-reference rules.

import { describe, expect, it } from "vitest";
import {
  inlineCodePathText,
  parseFileReference,
  splitFileCitation,
  trailingLineNote,
} from "./fileReferences";

describe("splitFileCitation", () => {
  it.each([
    ["a.ts:12", { path: "a.ts", line: 12 }],
    ["a.ts:12:5", { path: "a.ts", line: 12, column: 5 }],
    ["a.ts:12-18", { path: "a.ts", line: 12, endLine: 18 }],
    ["a.ts:104–106", { path: "a.ts", line: 104, endLine: 106 }],
    ["a.ts:580,1116,1863", { path: "a.ts", line: 580 }],
    ["a.ts#L12C5", { path: "a.ts", line: 12, column: 5 }],
    ["a.ts#L12-L18", { path: "a.ts", line: 12, endLine: 18 }],
  ])("splits %s", (text, expected) => {
    expect(splitFileCitation(text)).toEqual({ ...expected, hasPosition: true });
  });
});

describe("parseFileReference in inline code", () => {
  it.each([
    ["src/app.ts:42", ["src/app.ts"]],
    ["b/server/index.js#L10", ["b/server/index.js", "server/index.js"]],
    ["~/.config/omnigent/settings.json", ["~/.config/omnigent/settings.json"]],
    ["./docs/design.md", ["docs/design.md"]],
    ["../notes/log.txt", ["../notes/log.txt"]],
    ["/etc/hosts", ["/etc/hosts"]],
    ["cli_auth.py:753-755", ["cli_auth.py"]],
    ["Makefile:12", ["Makefile"]],
    ["docs/", ["docs"]],
    ["devtools/ai", ["devtools/ai"]],
    ["Architecture & Migration/plan.md", ["Architecture & Migration/plan.md"]],
    ["docs/Design - Notes.md", ["docs/Design - Notes.md"]],
    [
      "accounts/Example (EMEA)/Predictive Optimization/notes.md",
      ["accounts/Example (EMEA)/Predictive Optimization/notes.md"],
    ],
    [
      '"build/mac/Omnigent Dev.app/Contents/MacOS/Omnigent Dev"',
      ["build/mac/Omnigent Dev.app/Contents/MacOS/Omnigent Dev"],
    ],
    // A bare name parses; the existence check decides whether it is worth a listing.
    [".gitignore", [".gitignore"]],
    ["Jenkinsfile", ["Jenkinsfile"]],
    ["app/routes/posts.$slug.tsx", ["app/routes/posts.$slug.tsx"]],
  ])("reads %s", (text, candidates) => {
    expect(parseFileReference(text, "code")?.candidates).toEqual(candidates);
  });

  it("marks a trailing slash as naming a folder", () => {
    expect(parseFileReference("~/.cache/omnigent/", "code")?.folderHint).toBe(true);
    expect(parseFileReference("src/app.ts", "code")?.folderHint).toBe(false);
  });

  it.each([
    "git status",
    "npm run build",
    "npm test src/app.ts",
    "rg pattern -n src",
    "https://example.com/a.md",
    "omnigent/stores/*/sqlalchemy_store.py",
    "~/worktrees/omnigent-<branch>",
    "agentbricks/mas/third_party/omnigent/...",
    "~/.cache/omni-fast-venv-…",
    "/v1/sessions/{id}",
    "$HOME/notes.md",
    "C:\\repo\\project\\main.rs:12:5",
    "a / b",
    "docs/notes.md#heading",
    "docs/page.md?raw=1",
    "~",
    "file:///home/u/ws/notes.md",
    "python scripts/x.py",
    "git checkout -- src/app.ts",
    "cat ~/.config/app.json",
  ])("rejects %s", (text) => {
    expect(parseFileReference(text, "code")).toBeNull();
  });
});

describe("inlineCodePathText", () => {
  it.each([
    [' "src/a.ts:3" ', "src/a.ts:3"],
    ["'docs/'", "docs/"],
    ['"half', '"half'],
  ])("reads %s as %s", (raw, text) => {
    expect(inlineCodePathText(raw)).toBe(text);
  });
});

describe("parseFileReference in a link target", () => {
  it.each([
    ["/home/u/ws/My Project/My Report.md:3", ["/home/u/ws/My Project/My Report.md"]],
    ["a/notes.md", ["a/notes.md", "notes.md"]],
    ["~", ["~"]],
  ])("reads %s", (text, candidates) => {
    expect(parseFileReference(text, "link")?.candidates).toEqual(candidates);
  });

  it.each(["/", ".", "..", "https://example.com/a.md"])("rejects %s", (text) => {
    expect(parseFileReference(text, "link")).toBeNull();
  });
});

describe("trailingLineNote", () => {
  it.each([
    [" (lines 104–106) more", { line: 104, endLine: 106 }],
    [" (line 7)", { line: 7 }],
    [" (L12-L20)", { line: 12, endLine: 20 }],
  ])("reads %s", (text, expected) => {
    expect(trailingLineNote(text)).toEqual(expected);
  });

  it("ignores other parentheticals", () => {
    expect(trailingLineNote(" (see below)")).toBeNull();
  });
});
