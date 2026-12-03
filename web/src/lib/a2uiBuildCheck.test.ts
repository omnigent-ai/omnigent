import {
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { A2UI_RENDERER_MARKER, filesWithA2uiRenderer } from "../../scripts/check-a2ui-build";

function buildDir(files: Record<string, string>): string {
  const dir = mkdtempSync(path.join(tmpdir(), "a2ui-build-"));
  for (const [name, content] of Object.entries(files)) {
    mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
    writeFileSync(path.join(dir, name), content);
  }
  return dir;
}

function jsFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) return jsFiles(full);
    return name.endsWith(".js") ? [full] : [];
  });
}

describe("check-a2ui-build", () => {
  it("finds the chunks that ship the A2UI renderer", () => {
    const dir = buildDir({
      "assets/index-abc.js": "console.log('chat');",
      "assets/A2uiSurfaceBlock-def.js": `throw new Error("x ${A2UI_RENDERER_MARKER}")`,
      "assets/index-abc.css": A2UI_RENDERER_MARKER,
    });

    expect(filesWithA2uiRenderer(dir)).toEqual([path.join(dir, "assets/A2uiSurfaceBlock-def.js")]);
  });

  it("reports nothing for a build without the renderer", () => {
    expect(filesWithA2uiRenderer(buildDir({ "assets/index-abc.js": "chat" }))).toEqual([]);
  });

  it("uses a marker that @a2ui/web_core actually ships", () => {
    const entry = createRequire(import.meta.url).resolve("@a2ui/web_core");
    const sources = jsFiles(path.dirname(entry)).filter((file) => !file.endsWith(".test.js"));

    expect(sources.some((file) => readFileSync(file, "utf8").includes(A2UI_RENDERER_MARKER))).toBe(
      true,
    );
  });
});
