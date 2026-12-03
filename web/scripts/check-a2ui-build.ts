// Checks whether a web build ships the A2UI renderer, which only
// `VITE_OMNIGENT_A2UI=true` builds should.
//
//   node scripts/check-a2ui-build.ts [--expect-included] [build-dir]
//
// Exits 1 when the renderer is present but not expected, or expected but absent.
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/** A validation message in @a2ui/web_core's processor; no Omnigent module contains it. */
export const A2UI_RENDERER_MARKER = "must be a valid UAX #31 identifier";

/** The build's JavaScript files that contain A2UI renderer code. */
export function filesWithA2uiRenderer(dir: string): string[] {
  const found: string[] = [];
  for (const name of readdirSync(dir).sort()) {
    const file = path.join(dir, name);
    if (statSync(file).isDirectory()) found.push(...filesWithA2uiRenderer(file));
    else if (name.endsWith(".js") && readFileSync(file, "utf8").includes(A2UI_RENDERER_MARKER)) {
      found.push(file);
    }
  }
  return found;
}

function main(args: string[]): number {
  const expectIncluded = args.includes("--expect-included");
  // Vite's outDir for the web build (see vite.config.ts).
  const dir =
    args.find((arg) => !arg.startsWith("--")) ??
    fileURLToPath(new URL("../../omnigent/server/static/web-ui", import.meta.url));
  const found = filesWithA2uiRenderer(dir);
  if (expectIncluded && found.length === 0) {
    console.error(`No A2UI renderer code in ${dir}; build with VITE_OMNIGENT_A2UI=true.`);
    return 1;
  }
  if (!expectIncluded && found.length > 0) {
    console.error(`A2UI renderer code shipped without VITE_OMNIGENT_A2UI:\n${found.join("\n")}`);
    return 1;
  }
  console.log(expectIncluded ? `A2UI renderer present in ${dir}` : `No A2UI renderer in ${dir}`);
  return 0;
}

const isCli =
  import.meta.url.startsWith("file:") &&
  process.argv[1] !== undefined &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isCli) {
  process.exitCode = main(process.argv.slice(2));
}
