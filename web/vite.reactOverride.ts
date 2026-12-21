import { realpathSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { mergeConfig, type ConfigEnv, type Plugin, type UserConfig } from "vite";
import { runInlineLoader } from "./src/reactOverride/inlineLoader";
import { reloadOnReact18 } from "./src/reactOverride/reloadOnReact18";

const nodeRequire = createRequire(import.meta.url);

export function checkReactChunks(webDir: string): Plugin {
  const requireFromWeb = createRequire(path.join(webDir, "package.json"));
  const shimDir = path.join(webDir, "src/reactOverride/shims");
  const react18Entry = realpathSync(requireFromWeb.resolve("react"));
  const roots18 = ["react", "react-dom", "react-is-18"].map((name) =>
    path.dirname(realpathSync(requireFromWeb.resolve(name))),
  );
  const roots19 = ["react-19", "react-dom-19", "react-is-19"].map((name) =>
    path.dirname(realpathSync(requireFromWeb.resolve(name))),
  );
  const proxies = ["react19-internal.cjs", "react19-dom-internal.cjs"].map((name) =>
    path.join(shimDir, name),
  );
  const srcDir = path.resolve(webDir, "src") + "/";
  const overrideDir = path.resolve(webDir, "src/reactOverride") + "/";
  const isInside = (id: string, root: string) => id.startsWith(root + "/");
  return {
    name: "check-react-chunks",
    generateBundle(_, bundle) {
      const chunks = Object.values(bundle).filter((item) => item.type === "chunk");
      const app = chunks.find(
        (chunk) => chunk.isEntry && chunk.facadeModuleId?.endsWith("/index.html"),
      );
      const react19 = chunks.find(
        (chunk) =>
          chunk.isEntry && chunk.facadeModuleId?.endsWith("/src/reactOverride/react19Entry.ts"),
      );
      if (!app || !react19) this.error("Missing app or React 19 entry");
      const byName = new Map(chunks.map((chunk) => [chunk.fileName, chunk]));
      const closure = (first: string, includeDynamic: boolean) => {
        const seen = new Set<string>(),
          queue = [first];
        while (queue.length) {
          const name = queue.pop()!;
          if (seen.has(name)) continue;
          seen.add(name);
          const chunk = byName.get(name);
          queue.push(
            ...(chunk?.imports ?? []),
            ...(includeDynamic ? (chunk?.dynamicImports ?? []) : []),
          );
        }
        return seen;
      };
      const appStatic = closure(app.fileName, false);
      const appGraph = closure(app.fileName, true);
      const react19Graph = closure(react19.fileName, true);
      const errors: string[] = [];
      if (!react19.exports.includes("default"))
        errors.push("React 19 entry missing setup promise export");
      for (const proxy of proxies) {
        const info = this.getModuleInfo(proxy);
        for (const importer of [...(info?.importers ?? []), ...(info?.dynamicImporters ?? [])])
          if (!roots19.slice(0, 2).some((root) => isInside(importer, root)))
            errors.push(`19 proxy imported from outside 19 packages: ${importer} -> ${proxy}`);
      }
      for (const chunk of chunks)
        for (const id of Object.keys(chunk.modules)) {
          if (
            roots19.some((root19) => isInside(id, root19)) &&
            (!react19Graph.has(chunk.fileName) || appGraph.has(chunk.fileName))
          )
            errors.push(`19 outside isolated loader graph: ${id} in ${chunk.fileName}`);
          const root = roots18.find((packageRoot) => isInside(id, packageRoot));
          if (root)
            for (const importer of [
              ...(this.getModuleInfo(id)?.importers ?? []),
              ...(this.getModuleInfo(id)?.dynamicImporters ?? []),
            ]) {
              if (!isInside(importer, root) && !isInside(importer, shimDir))
                errors.push(`unshimmed installed React import: ${importer} -> ${id}`);
            }
          if (react19Graph.has(chunk.fileName)) {
            if (root || (isInside(id, shimDir) && !proxies.includes(id)))
              errors.push(`18 code in 19 loader graph: ${id}`);
            if (id.startsWith(srcDir) && !id.startsWith(overrideDir))
              errors.push(`app code in 19 loader graph: ${id}`);
          }
        }
      if (
        ![...appStatic].some((name) => Object.hasOwn(byName.get(name)?.modules ?? {}, react18Entry))
      )
        errors.push("React 18 missing from app entry static closure");
      if (errors.length) this.error(errors.slice(0, 20).join("\n"));
    },
  };
}

function react19InternalAliases(webDir: string): Plugin {
  const shimDir = path.join(webDir, "src/reactOverride/shims");
  const roots = ["react-19", "react-dom-19"].map(
    (name) => path.dirname(realpathSync(nodeRequire.resolve(name))) + "/",
  );
  return {
    name: "react19-internal-aliases",
    enforce: "pre",
    resolveId(source, importer) {
      if (!importer || !roots.some((root) => importer.startsWith(root))) return;
      if (source === "react" || source === path.join(shimDir, "react.cjs"))
        return path.join(shimDir, "react19-internal.cjs");
      if (source === "react-dom" || source === path.join(shimDir, "react-dom.cjs"))
        return path.join(shimDir, "react19-dom-internal.cjs");
      return undefined;
    },
  };
}

export function replaceAppEntryScript(
  html: string,
  appUrl: string,
  command: "build" | "serve",
  replacement: string,
): string {
  const count = html.split(appUrl).length - 1;
  if (count !== 1) throw new Error(`Expected one app entry URL, found ${count}`);
  const crossorigin = command === "build" ? " crossorigin" : "";
  const entry = `<script type="module"${crossorigin} src="${appUrl}"></script>`;
  const parts = html.split(entry);
  if (parts.length !== 2) throw new Error("Expected a canonical app entry script");
  return parts[0] + replacement + parts[1];
}

function holdAppInHtml(command: "build" | "serve"): Plugin {
  return {
    name: "hold-app-in-html",
    transformIndexHtml: {
      order: "post",
      handler(html, ctx) {
        let appUrl = "/src/main.tsx",
          react19Url = "/src/reactOverride/react19Entry.ts";
        if (command === "build") {
          const chunks = Object.values(ctx.bundle ?? {}).filter((item) => item.type === "chunk");
          const app = chunks.find(
            (chunk) => chunk.isEntry && chunk.facadeModuleId?.endsWith("/index.html"),
          );
          const react19 = chunks.find(
            (chunk) =>
              chunk.isEntry && chunk.facadeModuleId?.endsWith("/src/reactOverride/react19Entry.ts"),
          );
          if (!app || !react19) throw new Error("Missing app or React 19 entry");
          appUrl = `./${app.fileName}`;
          react19Url = `./${react19.fileName}`;
        }
        const replacement = `<link id="omnigent-app-entry" rel="modulepreload" crossorigin href="${appUrl}">
<meta name="omnigent-react19-entry" content="${react19Url}">
<script type="module" data-omnigent-loader>
(${runInlineLoader.toString()})(url => import(url), ${reloadOnReact18.toString()}, ${command === "serve"});
</script>`;
        return replaceAppEntryScript(html, appUrl, command, replacement);
      },
    },
  };
}

function reactOverrideConfig(webDir: string, command: "build" | "serve") {
  const shimDir = path.join(webDir, "src/reactOverride/shims");
  const shim = (name: string) => path.join(shimDir, name + ".cjs");
  const aliases = [
    { find: /^react-19-loader$/, replacement: path.join(webDir, "src/reactOverride/react19.cjs") },
    { find: /^react$/, replacement: shim("react") },
    { find: /^react\/jsx-runtime$/, replacement: shim("jsx-runtime") },
    { find: /^react\/jsx-dev-runtime$/, replacement: shim("jsx-dev-runtime") },
    { find: /^react-dom$/, replacement: shim("react-dom") },
    { find: /^react-dom\/client$/, replacement: shim("react-dom-client") },
    { find: /^react-is$/, replacement: shim("react-is") },
    { find: /^react-is-18$/, replacement: nodeRequire.resolve("react-is-18") },
    { find: /^react-18$/, replacement: nodeRequire.resolve("react") },
    { find: /^react-18\/jsx-runtime$/, replacement: nodeRequire.resolve("react/jsx-runtime") },
    {
      find: /^react-18\/jsx-dev-runtime$/,
      replacement: nodeRequire.resolve("react/jsx-dev-runtime"),
    },
    { find: /^react-dom-18$/, replacement: nodeRequire.resolve("react-dom") },
    { find: /^react-dom-18\/client$/, replacement: nodeRequire.resolve("react-dom/client") },
  ];
  return {
    aliases,
    plugins: [
      react19InternalAliases(webDir),
      ...(command === "build" ? [checkReactChunks(webDir)] : []),
      holdAppInHtml(command),
    ],
    optimizeDeps: {
      include: [
        "react-19-loader",
        "react",
        "react/jsx-runtime",
        "react/jsx-dev-runtime",
        "react-dom",
        "react-dom/client",
        "react-is",
      ],
      rolldownOptions: { plugins: [react19InternalAliases(webDir)] },
    },
    rollupOptions: {
      preserveEntrySignatures: "allow-extension" as const,
      input: {
        index: path.join(webDir, "index.html"),
        react19: path.join(webDir, "src/reactOverride/react19Entry.ts"),
      },
    },
  };
}

export function withReactOverride(config: UserConfig, env: ConfigEnv, webDir: string): UserConfig {
  if (env.mode === "test" || process.env.VITEST !== undefined) return config;
  const override = reactOverrideConfig(webDir, env.command);
  return mergeConfig(config, {
    plugins: override.plugins,
    resolve: { alias: override.aliases },
    optimizeDeps: override.optimizeDeps,
    build: { rollupOptions: override.rollupOptions },
  });
}
