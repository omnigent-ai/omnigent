// Test React bundle isolation and the generated startup path.
import { execFileSync } from "node:child_process";
import {
  copyFileSync,
  cpSync,
  mkdtempSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { runInNewContext } from "node:vm";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

const web = process.cwd();
const react18 = realpathSync(path.join(web, "node_modules/react/index.js"));
const react19 = realpathSync(path.join(web, "node_modules/react-19/index.js"));
let root: string;

function build(breakRule?: number): string {
  const appImport = `import React from "./reactOverride/shims/react.cjs"; globalThis.appReact = React.version;`;
  const entryImport = `import React from ${JSON.stringify(react19)}; globalThis.loaderReact = React.version;`;
  const app = breakRule === 2 ? "globalThis.appStarted = true;" : appImport;
  const badApp: Record<number, string> = {
    1: `import Bad from ${JSON.stringify(react19)}; globalThis.bad = Bad.version;`,
    3: `import Bad from ${JSON.stringify(react18)}; globalThis.bad = Bad.version;`,
    4: 'import Bad from "./reactOverride/shims/react19-internal.cjs"; globalThis.bad = Bad;',
    8: 'import Bad from "./other/reactOverride/shims/fake.cjs"; globalThis.bad = Bad.version;',
  };
  const badEntry: Record<number, string> = {
    5: `import Bad from ${JSON.stringify(react18)}; globalThis.bad = Bad.version;`,
    6: 'import { value } from "../appOnly.js"; globalThis.bad = value;',
  };
  const extraImports =
    breakRule === 9
      ? Array.from({ length: 25 }, (_, index) => {
          const filename = `unshimmed-${index}.js`;
          writeFileSync(
            path.join(root, "src", filename),
            `import React from ${JSON.stringify(react18)}; globalThis.fixture${index} = React.version;`,
          );
          return `import "./${filename}";`;
        }).join("\n")
      : "";
  writeFileSync(
    path.join(root, "src/app.js"),
    `${app}\n${badApp[breakRule ?? 0] ?? ""}\n${extraImports}`,
  );
  writeFileSync(
    path.join(root, "src/reactOverride/react19Entry.ts"),
    `${entryImport}\n${badEntry[breakRule ?? 0] ?? ""}\n${breakRule === 7 ? "" : "export default Promise.resolve();"}`,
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

function createFixture(directory: string) {
  mkdirSync(path.join(directory, "src/reactOverride/shims"), { recursive: true });
  mkdirSync(path.join(directory, "src/other/reactOverride/shims"), { recursive: true });
  writeFileSync(
    path.join(directory, "src/other/reactOverride/shims/fake.cjs"),
    `module.exports = require(${JSON.stringify(react18)});`,
  );
  const modules = path.join(directory, "node_modules");
  mkdirSync(modules);
  for (const name of ["react", "react-dom", "react-19", "react-dom-19"]) {
    symlinkSync(
      realpathSync(path.join(web, "node_modules", name)),
      path.join(modules, name),
      "dir",
    );
  }
  writeFileSync(
    path.join(directory, "index.html"),
    '<script type="module" src="/src/app.js"></script>',
  );
  writeFileSync(
    path.join(directory, "src/appOnly.js"),
    'globalThis.fixtureLoaded = true; export const value = "app";',
  );
  writeFileSync(
    path.join(directory, "src/reactOverride/shims/react.cjs"),
    `module.exports = require(${JSON.stringify(react18)});`,
  );
  writeFileSync(
    path.join(directory, "src/reactOverride/shims/react19-internal.cjs"),
    "module.exports = globalThis.__OMNIGENT_REACT_OVERRIDE;",
  );
}

describe("React bundle check", { timeout: 30_000 }, () => {
  beforeAll(() => {
    root = mkdtempSync(path.join(os.tmpdir(), "react-chunks-"));
    createFixture(root);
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
  it("reports how many bundle errors were omitted", () => {
    expect(build(9)).toMatch(/\(\+\d+ more\)/);
  });
  it.each([
    [1, "19 outside isolated loader graph"],
    [2, "React 18 missing from app entry static closure"],
    [3, "unshimmed installed React import"],
    [4, "19 proxy imported from outside 19 packages"],
    [5, "18 code in 19 loader graph"],
    [6, "app code in 19 loader graph"],
    [7, "React 19 entry missing setup promise export"],
  ])("rejects broken graph rule %i", (rule, message) => {
    expect(build(rule)).toContain(message);
  });

  it("builds and runs the default startup path through the real override config", async () => {
    const fixture = path.join(root, "startup");
    createFixture(fixture);
    const source = path.join(web, "src/reactOverride");
    const destination = path.join(fixture, "src/reactOverride");
    cpSync(path.join(source, "shims"), path.join(destination, "shims"), { recursive: true });
    for (const name of [
      "react19.cjs",
      "react19Entry.ts",
      "setupReactOverride.ts",
      "reloadOnReact18.ts",
    ]) {
      copyFileSync(path.join(source, name), path.join(destination, name));
    }
    writeFileSync(
      path.join(fixture, "src/main.tsx"),
      'import React from "react"; globalThis.fixtureReact = React.version;',
    );
    writeFileSync(
      path.join(fixture, "index.html"),
      '<html><head></head><body><script type="module" src="/src/main.tsx"></script></body></html>',
    );
    writeFileSync(
      path.join(fixture, "vite.config.ts"),
      // The app's chunk groups too, so the build fails if they pull React 19 into an app chunk.
      `import { appChunkGroups } from ${JSON.stringify(path.join(web, "vite.chunks.ts"))};
      import { withReactOverride } from ${JSON.stringify(path.join(web, "vite.reactOverride.ts"))};
      export default withReactOverride({ root: ${JSON.stringify(fixture)}, base: "./", logLevel: "silent", build: { rollupOptions: { output: { codeSplitting: { groups: appChunkGroups } } } } }, { command: "build", mode: "production" }, ${JSON.stringify(fixture)});`,
    );
    const env = { ...process.env };
    delete env.VITEST;
    execFileSync(
      process.execPath,
      [
        path.join(web, "node_modules/vite/bin/vite.js"),
        "build",
        "--config",
        path.join(fixture, "vite.config.ts"),
      ],
      { cwd: fixture, env, encoding: "utf8", stdio: "pipe" },
    );

    const dist = path.join(fixture, "dist");
    const html = readFileSync(path.join(dist, "index.html"), "utf8");
    const doc = new DOMParser().parseFromString(html, "text/html");
    const app = doc.querySelector<HTMLLinkElement>('#omnigent-app-entry[rel="modulepreload"]');
    const react19Meta = doc.querySelector<HTMLMetaElement>('meta[name="omnigent-react19-entry"]');
    expect(app?.getAttribute("href")).toMatch(/^\.\/assets\/.*\.js$/);
    expect(react19Meta?.content).toMatch(/^\.\/assets\/.*\.js$/);
    // The only script is the external loader, so a CSP that blocks inline scripts still starts the app.
    const scriptTags = [...doc.querySelectorAll("script")].map((script) => script.outerHTML);
    expect(scriptTags).toEqual([
      expect.stringMatching(
        /^<script type="module" crossorigin="" src="\.\/assets\/react-loader-[0-9a-f]{8}\.js"><\/script>$/,
      ),
    ]);
    if (!app) throw new Error("Missing generated loader elements");
    const loaderSrc = doc.querySelector("script")?.getAttribute("src") ?? "";
    const sourceText = readFileSync(path.join(dist, loaderSrc), "utf8");
    expect(sourceText).toContain("url => import(url)");
    const runGeneratedLoader = async (
      target: Document,
      importModule: (url: string) => Promise<{ default?: unknown }>,
    ) => {
      const appended: string[] = [];
      const append = target.head.append.bind(target.head);
      const appendSpy = vi.spyOn(target.head, "append").mockImplementation((...nodes) => {
        append(...nodes);
        for (const node of nodes) {
          if (node instanceof HTMLScriptElement) {
            appended.push(node.src);
            queueMicrotask(() => node.dispatchEvent(new Event("load")));
          }
        }
      });
      try {
        await runInNewContext(sourceText.replace("url => import(url)", "importModule"), {
          window,
          document: target,
          importModule,
          URL,
          console,
        });
      } finally {
        appendSpy.mockRestore();
      }
      return appended;
    };
    // Selected 19 imports the <meta> entry, then the app. Each import resolves like import() in
    // the loader file, against the loader's own URL, so a URL not resolved against the base fails.
    const run19 = async (served: string, baseHref?: string) => {
      const target = new DOMParser().parseFromString(served, "text/html");
      if (baseHref) {
        const base = target.createElement("base");
        base.href = baseHref;
        target.head.prepend(base);
      }
      const loaderUrl = target.querySelector("script")?.src ?? "";
      const meta = target.querySelector<HTMLMetaElement>('meta[name="omnigent-react19-entry"]');
      const react19Url = new URL(meta?.content ?? "", target.baseURI).href;
      const imported: string[] = [];
      window.__OMNIGENT_REACT_VERSION = 19;
      const appended = await runGeneratedLoader(target, async (url) => {
        imported.push(new URL(url, loaderUrl).href);
        return imported.at(-1) === react19Url ? { default: Promise.resolve() } : {};
      });
      const appUrl = target.querySelector<HTMLLinkElement>("#omnigent-app-entry")?.href;
      return { imported, appended, loaderUrl, expected: [react19Url, appUrl] };
    };

    try {
      delete window.__OMNIGENT_REACT_VERSION;
      const importModule = vi.fn(async (_url: string) => ({}));
      // React 18 appends exactly one app module script, so the load event waits for the app.
      expect(await runGeneratedLoader(doc, importModule)).toEqual([app.href]);
      expect(importModule).toHaveBeenCalledExactlyOnceWith(app.href);

      const prefixed = await run19(html, "https://example.test/prefix/");
      expect(prefixed.imported).toEqual(prefixed.expected);
      expect(prefixed.appended).toEqual([prefixed.expected[1]]);
      expect(prefixed.imported).toEqual([
        expect.stringMatching(/^https:\/\/example\.test\/prefix\/assets\/react19-.*\.js$/),
        expect.stringMatching(/^https:\/\/example\.test\/prefix\/assets\/index-.*\.js$/),
      ]);

      // The server's base-path rewrite (`="./` to `="<base>/`, <base> dropped) reaches the loader too.
      const rewritten = await run19(html.replaceAll('="./', '="/proxy/6767/'));
      expect(new URL(rewritten.loaderUrl).pathname).toMatch(
        /^\/proxy\/6767\/assets\/react-loader-/,
      );
      expect(rewritten.imported).toEqual(rewritten.expected);
      expect(new URL(rewritten.imported[0] ?? "").pathname).toMatch(/^\/proxy\/6767\/assets\//);
    } finally {
      delete window.__OMNIGENT_REACT_VERSION;
    }
  });
});
