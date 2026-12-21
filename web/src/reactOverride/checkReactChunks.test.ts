import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

const web = process.cwd();
const react18 = realpathSync(path.join(web, "node_modules/react/index.js"));
const react19 = realpathSync(path.join(web, "node_modules/react-19/index.js"));
let root: string;

function build(breakRule?: number): string {
  const appImport = `import React from "./reactOverride/shims/react.cjs"; globalThis.appReact = React.version;`;
  const entryImport = `import React from ${JSON.stringify(react19)}; globalThis.loaderReact = React.version;`;
  const app = breakRule === 2 ? "globalThis.appStarted = true;" : appImport;
  const badApp =
    breakRule === 1
      ? `import Bad from ${JSON.stringify(react19)}; globalThis.bad = Bad.version;`
      : breakRule === 3
        ? `import Bad from ${JSON.stringify(react18)}; globalThis.bad = Bad.version;`
        : breakRule === 4
          ? 'import Bad from "./reactOverride/shims/react19-internal.cjs"; globalThis.bad = Bad;'
          : breakRule === 8
            ? 'import Bad from "./other/reactOverride/shims/fake.cjs"; globalThis.bad = Bad.version;'
            : "";
  const badEntry =
    breakRule === 5
      ? `import Bad from ${JSON.stringify(react18)}; globalThis.bad = Bad.version;`
      : breakRule === 6
        ? 'import { value } from "../appOnly.js"; globalThis.bad = value;'
        : "";
  writeFileSync(path.join(root, "src/app.js"), `${app}\n${badApp}`);
  writeFileSync(
    path.join(root, "src/reactOverride/react19Entry.ts"),
    `${entryImport}\n${badEntry}\n${breakRule === 7 ? "" : "export default Promise.resolve();"}`,
  );
  try {
    execFileSync(
      process.execPath,
      [
        path.join(web, "node_modules/vite/bin/vite.js"),
        "build",
        "--config",
        path.join(root, "vite.config.ts"),
      ],
      { cwd: root, encoding: "utf8", stdio: "pipe" },
    );
    return "";
  } catch (error) {
    const failure = error as { stderr?: string; stdout?: string };
    return `${failure.stdout ?? ""}\n${failure.stderr ?? ""}`;
  }
}

describe("React bundle check", () => {
  beforeAll(() => {
    root = mkdtempSync(path.join(os.tmpdir(), "react-chunks-"));
    mkdirSync(path.join(root, "src/reactOverride/shims"), { recursive: true });
    mkdirSync(path.join(root, "src/other/reactOverride/shims"), { recursive: true });
    writeFileSync(
      path.join(root, "src/other/reactOverride/shims/fake.cjs"),
      `module.exports = require(${JSON.stringify(react18)});`,
    );
    const modules = path.join(root, "node_modules");
    mkdirSync(modules);
    for (const name of ["react", "react-dom", "react-19", "react-dom-19"]) {
      symlinkSync(
        realpathSync(path.join(web, "node_modules", name)),
        path.join(modules, name),
        "dir",
      );
    }
    for (const name of ["react-is-18", "react-is-19"]) {
      const directory = path.join(modules, name);
      mkdirSync(directory);
      writeFileSync(path.join(directory, "index.js"), "module.exports = {};\n");
    }
    writeFileSync(
      path.join(root, "index.html"),
      '<script type="module" src="/src/app.js"></script>',
    );
    writeFileSync(
      path.join(root, "src/appOnly.js"),
      'globalThis.fixtureLoaded = true; export const value = "app";',
    );
    writeFileSync(
      path.join(root, "src/reactOverride/shims/react.cjs"),
      `module.exports = require(${JSON.stringify(react18)});`,
    );
    writeFileSync(
      path.join(root, "src/reactOverride/shims/react19-internal.cjs"),
      "module.exports = globalThis.__OMNIGENT_REACT_OVERRIDE;",
    );
    writeFileSync(
      path.join(root, "vite.config.ts"),
      `import { checkReactChunks } from ${JSON.stringify(path.join(web, "vite.reactOverride.ts"))};
      export default { logLevel: "silent", plugins: [checkReactChunks(${JSON.stringify(root)})], build: { minify: false, rollupOptions: { preserveEntrySignatures: "allow-extension", input: { index: ${JSON.stringify(path.join(root, "index.html"))}, react19: ${JSON.stringify(path.join(root, "src/reactOverride/react19Entry.ts"))} } } } };`,
    );
  });
  afterAll(() => rmSync(root, { recursive: true, force: true }));

  it("accepts an isolated graph", () => expect(build()).toBe(""));
  it("rejects React 18 imported outside the shim directory", () => {
    expect(build(8)).toContain("unshimmed installed React import");
  });
  it.each([
    [1, "19 outside isolated loader graph"],
    [2, "React 18 missing from app entry static closure"],
    [3, "unshimmed installed React import"],
    [4, "19 proxy imported from outside 19 packages"],
    [5, "18 code in 19 loader graph"],
    [6, "app code in 19 loader graph"],
    [7, "React 19 entry missing setup promise export"],
  ])(
    "rejects broken graph rule %i",
    (rule, message) => {
      expect(build(rule)).toContain(message);
    },
    30_000,
  );
});
