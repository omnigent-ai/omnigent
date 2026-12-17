import { createRequire } from "node:module";
import { build, type Plugin } from "vite";

const resolveModule = createRequire(import.meta.url);

// Bundles one package module as a standalone IIFE so a test can run it in a sandbox.
export async function bundleModuleAsIife({
  entry,
  name,
  plugins,
}: {
  entry: string;
  name: string;
  plugins: Plugin[];
}): Promise<string> {
  const result = await build({
    configFile: false,
    logLevel: "silent",
    plugins,
    build: {
      write: false,
      lib: {
        entry: resolveModule.resolve(entry),
        formats: ["iife"],
        name,
      },
    },
  });
  if (!Array.isArray(result) || result[0].output[0].type !== "chunk") {
    throw new Error(`Expected a bundled ${entry} module`);
  }
  return result[0].output[0].code;
}
