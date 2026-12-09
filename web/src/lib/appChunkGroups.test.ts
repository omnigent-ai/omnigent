// @vitest-environment node
import { describe, expect, it } from "vitest";

import { appChunkGroups, STARTUP_CHUNK } from "../../vite.chunks";
import viteConfig from "../../vite.config";

type Group = (typeof appChunkGroups)[number];

/** The chunk the first group that takes `id` puts it in, as the bundler picks groups in order. */
function chunkFor(id: string): string | null {
  for (const group of appChunkGroups as readonly Group[]) {
    if (typeof group.name === "function") {
      const name = group.name(id);
      if (name) return name;
    }
  }
  return null;
}

const groupIndex = (predicate: (group: Group) => boolean) =>
  (appChunkGroups as readonly Group[]).findIndex(predicate);

describe("appChunkGroups", () => {
  it("is what the app build splits its chunks with", () => {
    const config = viteConfig({ command: "build", mode: "production" });
    const output = config.build?.rollupOptions?.output;
    expect(Array.isArray(output) ? undefined : output?.codeSplitting).toEqual({
      groups: appChunkGroups,
    });
  });

  it("keeps Vite's preload helper and oxc's transform helpers in a chunk of their own", () => {
    expect(chunkFor("\0vite/preload-helper.js")).toBe("runtime-helpers");
    expect(chunkFor("\0@oxc-project+runtime@0.139.0/helpers/esm/defineProperty.js")).toBe(
      "runtime-helpers",
    );
    expect(chunkFor("\0vite/modulepreload-polyfill.js")).toBeNull();
    expect(chunkFor("/repo/web/node_modules/@oxc-project/types/index.js")).toBeNull();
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

  it("leaves other modules to the default split", () => {
    expect(chunkFor("/repo/web/src/shell/CodeViewer.tsx")).toBeNull();
    expect(chunkFor("/repo/web/node_modules/@shikijs/themes/dist/github-dark.mjs")).toBeNull();
  });
});
