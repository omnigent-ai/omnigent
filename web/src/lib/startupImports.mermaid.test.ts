// @vitest-environment node
// Keeps Mermaid out of startup: app code may load it only through import(), on the first diagram.
import { readdirSync, readFileSync } from "node:fs";
import { join, relative, resolve } from "node:path";

import ts from "typescript";
import { expect, it } from "vitest";

const SRC = resolve(__dirname, "..");
const APP_MODULE = /\.tsx?$/;
const NOT_APP_CODE = /\.(test|stories)\.tsx?$|\.d\.ts$/;
// Mermaid and Streamdown's plugin for it, which imports Mermaid.
const MERMAID_PACKAGES = ["mermaid", "@streamdown/mermaid"];

const isMermaid = (specifier: string) =>
  MERMAID_PACKAGES.some((name) => specifier === name || specifier.startsWith(`${name}/`));

/** Value imports and re-exports; only `import type` and `import()` don't load a module with it. */
function valueImports(file: string): string[] {
  const source = ts.createSourceFile(file, readFileSync(file, "utf8"), ts.ScriptTarget.Latest);
  const specifiers: string[] = [];
  for (const statement of source.statements) {
    const declaration =
      ts.isImportDeclaration(statement) && statement.importClause?.isTypeOnly !== true
        ? statement
        : ts.isExportDeclaration(statement) && !statement.isTypeOnly
          ? statement
          : null;
    if (declaration?.moduleSpecifier && ts.isStringLiteral(declaration.moduleSpecifier))
      specifiers.push(declaration.moduleSpecifier.text);
  }
  return specifiers;
}

it("loads Mermaid only through import(), so no app module brings it into startup", () => {
  const eager = readdirSync(SRC, { recursive: true, encoding: "utf8" })
    .filter((path) => APP_MODULE.test(path) && !NOT_APP_CODE.test(path))
    .map((path) => join(SRC, path))
    .filter((file) => valueImports(file).some(isMermaid))
    .map((file) => relative(SRC, file));
  expect(eager).toEqual([]);
});
