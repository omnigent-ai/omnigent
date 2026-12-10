// @vitest-environment node
import { existsSync, readFileSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";

import ts from "typescript";
import { describe, expect, it } from "vitest";

const SRC = resolve(__dirname, "..");
const SOURCE_FILE = /\.[jt]sx?$/;
// In resolver order: the file with each extension, then a directory's index file.
const EXTENSIONS = [
  "",
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  "/index.ts",
  "/index.tsx",
  "/index.js",
  "/index.jsx",
];

/**
 * Specifiers a module imports for its values. Only `import type` drops an import: with
 * `verbatimModuleSyntax`, `import { type A } from "x"` still loads `x`, and `import()` loads later.
 */
function staticImports(file: string): string[] {
  const source = ts.createSourceFile(file, readFileSync(file, "utf8"), ts.ScriptTarget.Latest);
  const specifiers: string[] = [];
  for (const statement of source.statements) {
    if (ts.isImportDeclaration(statement)) {
      const typeOnly = statement.importClause?.isTypeOnly === true;
      if (!typeOnly && ts.isStringLiteral(statement.moduleSpecifier))
        specifiers.push(statement.moduleSpecifier.text);
    } else if (
      ts.isExportDeclaration(statement) &&
      !statement.isTypeOnly &&
      statement.moduleSpecifier &&
      ts.isStringLiteral(statement.moduleSpecifier)
    ) {
      specifiers.push(statement.moduleSpecifier.text);
    }
  }
  return specifiers;
}

/** The app source file a specifier names, or null for a package or an asset. */
function resolveAppModule(from: string, specifier: string): string | null {
  const bare = specifier.split("?", 1)[0];
  const base = bare.startsWith("@/")
    ? resolve(SRC, bare.slice(2))
    : bare.startsWith(".")
      ? resolve(dirname(from), bare)
      : null;
  if (base === null) return null;
  for (const extension of EXTENSIONS) {
    const candidate = base + extension;
    if (SOURCE_FILE.test(candidate) && existsSync(candidate)) return candidate;
  }
  return null;
}

/** Every app module the entry loads before the first screen, each with the module that imports it. */
function startupGraph(entry: string): Map<string, string | null> {
  const importer = new Map<string, string | null>([[entry, null]]);
  const queue = [entry];
  while (queue.length > 0) {
    const file = queue.shift()!;
    for (const specifier of staticImports(file)) {
      const target = resolveAppModule(file, specifier);
      if (target !== null && !importer.has(target)) {
        importer.set(target, file);
        queue.push(target);
      }
    }
  }
  return importer;
}

function importChain(graph: Map<string, string | null>, file: string): string {
  const chain: string[] = [];
  for (let current: string | null = file; current; current = graph.get(current) ?? null)
    chain.unshift(relative(SRC, current));
  return chain.join(" -> ");
}

describe("the first screen's static imports", () => {
  const graph = startupGraph(resolve(SRC, "main.tsx"));

  it("reach the app shell, so the walk follows real imports", () => {
    expect(graph.has(resolve(SRC, "shell/AppShell.tsx"))).toBe(true);
    expect(graph.has(resolve(SRC, "shell/FileViewer.tsx"))).toBe(true);
  });

  it.each([
    // The Markdown preview, rich text editor and media viewers, with their syntax and emoji data.
    "shell/CodeViewer.tsx",
    // The diff viewer and its syntax highlighter.
    "shell/PullRequestPanel.tsx",
    // The bundled space templates.
    "spaces/ui/SpaceTemplateGallery.tsx",
  ])("leave %s to load when it first shows", (module) => {
    const file = resolve(SRC, module);
    expect(graph.has(file), graph.has(file) ? importChain(graph, file) : "").toBe(false);
  });
});
