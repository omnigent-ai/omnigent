// @vitest-environment node
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";

import { build, type Rollup } from "vite";
import { describe, expect, it } from "vitest";

import { appChunkGroups, STARTUP_CHUNK } from "../../vite.chunks";
import viteConfig from "../../vite.config";

type Group = (typeof appChunkGroups)[number];

/**
 * The chunk the first group with a naming function gives `id`, or null. The startup group
 * selects by tag, which only the bundler can apply, so the fixture build below covers it.
 */
function namedChunkFor(id: string): string | null {
  for (const group of appChunkGroups as readonly Group[]) {
    if (typeof group.name !== "function") continue;
    const name = group.name(id);
    if (name) return name;
  }
  return null;
}

const groupIndex = (predicate: (group: Group) => boolean) =>
  (appChunkGroups as readonly Group[]).findIndex(predicate);

function writeFixture(root: string, files: Record<string, string>): void {
  for (const [path, content] of Object.entries(files)) {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    writeFileSync(join(root, path), content);
  }
}

const packageJson = (name: string, exports: unknown) =>
  JSON.stringify({ name, type: "module", exports });

describe("appChunkGroups", () => {
  it("is what the app build splits its chunks with", () => {
    const config = viteConfig({ command: "build", mode: "production" });
    const output = config.build?.rollupOptions?.output;
    expect(Array.isArray(output) ? undefined : output?.codeSplitting).toEqual({
      groups: appChunkGroups,
    });
  });

  it("keeps Vite's preload helper and oxc's transform helpers in a chunk of their own", () => {
    expect(namedChunkFor("\0vite/preload-helper.js")).toBe("runtime-helpers");
    expect(namedChunkFor("\0@oxc-project+runtime@0.139.0/helpers/esm/defineProperty.js")).toBe(
      "runtime-helpers",
    );
    expect(namedChunkFor("\0vite/modulepreload-polyfill.js")).toBeNull();
    expect(namedChunkFor("/repo/web/node_modules/@oxc-project/types/index.js")).toBeNull();
    expect(namedChunkFor("/repo/web/src/shell/CodeViewer.tsx")).toBeNull();
  });

  it("takes the helpers before any group that would pull them in with its own modules", () => {
    expect(
      groupIndex(
        (group) => typeof group.name === "function" && !!group.name("\0vite/preload-helper.js"),
      ),
    ).toBe(0);
  });

  it("puts the first screen's modules in one chunk, after streamdown and before Shiki", () => {
    const startup = groupIndex((group) => group.name === STARTUP_CHUNK);
    expect((appChunkGroups as readonly Group[])[startup]).toMatchObject({ tags: ["$initial"] });
    const streamdown = groupIndex(
      (group) =>
        typeof group.name === "function" &&
        group.name("/repo/web/node_modules/streamdown/dist/index.js") === "streamdown",
    );
    const shiki = groupIndex(
      (group) =>
        typeof group.name === "function" &&
        group.name("/repo/web/node_modules/shiki/dist/core.mjs") === "shiki",
    );
    // Streamdown's lazy facades must stay in its static chunk, so it claims its modules first.
    expect(streamdown).toBeGreaterThanOrEqual(0);
    expect(streamdown).toBeLessThan(startup);
    // A module the app and Shiki share then loads with the app rather than making the app load Shiki.
    expect(shiki).toBeGreaterThan(startup);
  });

  it("builds an app so that only its startup code loads at startup", async () => {
    const root = mkdtempSync(join(tmpdir(), "app-chunk-groups-"));
    try {
      writeFixture(root, {
        "index.html": '<script type="module" src="/main.js"></script>',
        "main.js": [
          'import { format } from "shared-format";',
          'import { greet } from "./startup.js";',
          'document.title = greet(format("app"));',
          'document.addEventListener("click", () => import("./later.js"));',
          'window.highlight = (code) => import("shiki").then((shiki) => shiki.codeToHtml(code));',
        ].join("\n"),
        "startup.js": "export const greet = (text) => `Hello, ${text}`;\n",
        "later.js": "export const later = true;\n",
        "node_modules/shared-format/package.json": packageJson("shared-format", "./index.js"),
        "node_modules/shared-format/index.js": "export const format = (text) => text.trim();\n",
        "node_modules/shiki/package.json": packageJson("shiki", "./index.js"),
        "node_modules/shiki/index.js": [
          'import { format } from "shared-format";',
          "export const codeToHtml = (code) =>",
          '  import("@shikijs/themes/github-dark").then(() => format(code));',
        ].join("\n"),
        "node_modules/@shikijs/themes/package.json": packageJson("@shikijs/themes", {
          "./github-dark": "./github-dark.js",
        }),
        "node_modules/@shikijs/themes/github-dark.js": "export default { name: 'github-dark' };\n",
      });
      const result = await build({
        root,
        configFile: false,
        logLevel: "silent",
        build: {
          write: false,
          minify: false,
          rollupOptions: { output: { codeSplitting: { groups: appChunkGroups } } },
        },
      });
      const [output] = (Array.isArray(result) ? result : [result]) as Rollup.RollupOutput[];
      const chunks = output.output.filter(
        (item): item is Rollup.OutputChunk => item.type === "chunk",
      );
      const chunkWith = (suffix: string) =>
        chunks.find((chunk) => Object.keys(chunk.modules).some((id) => id.endsWith(suffix)));
      const entry = chunks.find((chunk) => chunk.isEntry)!;
      const loadsAtStartup = (chunk: Rollup.OutputChunk | undefined) =>
        chunk === entry || (chunk !== undefined && entry.imports.includes(chunk.fileName));

      expect(loadsAtStartup(chunkWith("/startup.js"))).toBe(true);
      // Shared with Shiki, but the app needs it first, so it loads with the app.
      expect(loadsAtStartup(chunkWith("/shared-format/index.js"))).toBe(true);
      const shiki = chunkWith("/node_modules/shiki/index.js");
      expect(shiki?.name).toBe("shiki");
      expect(loadsAtStartup(shiki)).toBe(false);
      expect(chunkWith("/@shikijs/themes/github-dark.js")).not.toBe(shiki);
      expect(loadsAtStartup(chunkWith("/later.js"))).toBe(false);
      expect(chunkWith("vite/preload-helper.js")?.name).toBe("runtime-helpers");
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  }, 60_000);
});
