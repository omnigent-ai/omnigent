// A/B variant build: the web app with web/src/lib/telemetry.ts replaced by a
// lazy stub, so zone.js is not installed when no OTLP endpoint is set.
//   pnpm --filter web exec vite build --config ../dev/benchmarks/e2e/webui/variants/vite.nozone.config.mts --outDir /tmp/webui-nozone
import path from "node:path";
import base from "../../../../../web/vite.config";

const stub = path.resolve(import.meta.dirname, "telemetry-lazy.ts");

export default async (env: { command: string; mode: string }) => {
  const config = await (typeof base === "function" ? base(env as never) : base);
  return {
    ...config,
    root: path.resolve(import.meta.dirname, "../../../../../web"),
    plugins: [
      {
        name: "variant-telemetry-stub",
        enforce: "pre" as const,
        resolveId(source: string) {
          return /(^|\/)lib\/telemetry$/.test(source) ? stub : null;
        },
      },
      ...(config.plugins ?? []),
    ],
  };
};
