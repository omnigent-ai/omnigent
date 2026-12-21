import { realpathSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import {
  mergeConfig,
  type ConfigEnv,
  type IndexHtmlTransformContext,
  type Plugin,
  type UserConfig,
} from "vite";
import { runInlineLoader } from "./src/reactOverride/inlineLoader";
import { reloadOnReact18 } from "./src/reactOverride/reloadOnReact18";

function normalizeModuleId(id: string): string {
  return id.replaceAll("\\", "/");
}

export function isWithinPath(id: string, root: string): boolean {
  return normalizeModuleId(id).startsWith(`${normalizeModuleId(root)}/`);
}

function resolveReactPaths(webDir: string) {
  const requireFromWeb = createRequire(path.join(webDir, "package.json"));
  const resolvePackage = (name: string) =>
    normalizeModuleId(realpathSync(requireFromWeb.resolve(name)));
  const packageRoot = (name: string) => normalizeModuleId(path.dirname(resolvePackage(name)));
  const shimDir = normalizeModuleId(path.join(webDir, "src/reactOverride/shims"));
  const roots19Internal = [packageRoot("react-19"), packageRoot("react-dom-19")];
  return {
    resolvePackage,
    shimDir,
    srcDir: normalizeModuleId(path.join(webDir, "src")),
    overrideDir: normalizeModuleId(path.join(webDir, "src/reactOverride")),
    react18Entry: resolvePackage("react"),
    roots18: [packageRoot("react"), packageRoot("react-dom"), packageRoot("react-is-18")],
    roots19Internal,
    roots19: [...roots19Internal, packageRoot("react-is-19")],
    proxies: ["react19-internal.cjs", "react19-dom-internal.cjs"].map((name) =>
      normalizeModuleId(path.join(shimDir, name)),
    ),
  };
}

type ReactPaths = ReturnType<typeof resolveReactPaths>;

function findEntryChunks(bundle: IndexHtmlTransformContext["bundle"]) {
  const chunks = Object.values(bundle ?? {}).filter((item) => item.type === "chunk");
  const app = chunks.find(
    (chunk) =>
      chunk.isEntry && normalizeModuleId(chunk.facadeModuleId ?? "").endsWith("/index.html"),
  );
  const react19 = chunks.find(
    (chunk) =>
      chunk.isEntry &&
      normalizeModuleId(chunk.facadeModuleId ?? "").endsWith("/src/reactOverride/react19Entry.ts"),
  );
  if (!app || !react19) throw new Error("Missing app or React 19 entry");
  return { chunks, app, react19 };
}

function createReactChunkCheck(paths: ReactPaths): Plugin {
  const { shimDir, srcDir, overrideDir, react18Entry, roots18, roots19Internal, roots19, proxies } =
    paths;
  return {
    name: "check-react-chunks",
    generateBundle(_, bundle) {
      const { chunks, app, react19 } = findEntryChunks(bundle);
      const byName = new Map(chunks.map((chunk) => [chunk.fileName, chunk]));
      // Module info is keyed by the bundler's raw ID, which uses backslashes on Windows.
      const rawIds = new Map(
        chunks
          .flatMap((chunk) => Object.keys(chunk.modules))
          .map((id) => [normalizeModuleId(id), id]),
      );
      const moduleInfo = (id: string) => this.getModuleInfo(rawIds.get(id) ?? id);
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
        const info = moduleInfo(proxy);
        for (const importer of [...(info?.importers ?? []), ...(info?.dynamicImporters ?? [])])
          if (!roots19Internal.some((root) => isWithinPath(importer, root)))
            errors.push(`19 proxy imported from outside 19 packages: ${importer} -> ${proxy}`);
      }
      for (const chunk of chunks)
        for (const moduleId of Object.keys(chunk.modules)) {
          const id = normalizeModuleId(moduleId);
          if (
            roots19.some((root) => isWithinPath(id, root)) &&
            (!react19Graph.has(chunk.fileName) || appGraph.has(chunk.fileName))
          )
            errors.push(`19 outside isolated loader graph: ${id} in ${chunk.fileName}`);
          const root = roots18.find((packageRoot) => isWithinPath(id, packageRoot));
          const info = root ? this.getModuleInfo(moduleId) : null;
          if (root)
            for (const importer of [
              ...(info?.importers ?? []),
              ...(info?.dynamicImporters ?? []),
            ]) {
              if (!isWithinPath(importer, root) && !isWithinPath(importer, shimDir))
                errors.push(`unshimmed installed React import: ${importer} -> ${id}`);
            }
          if (react19Graph.has(chunk.fileName)) {
            if (root || (isWithinPath(id, shimDir) && !proxies.includes(id)))
              errors.push(`18 code in 19 loader graph: ${id}`);
            if (isWithinPath(id, srcDir) && !isWithinPath(id, overrideDir))
              errors.push(`app code in 19 loader graph: ${id}`);
          }
        }
      if (
        ![...appStatic].some((name) =>
          Object.keys(byName.get(name)?.modules ?? {}).some(
            (id) => normalizeModuleId(id) === react18Entry,
          ),
        )
      )
        errors.push("React 18 missing from app entry static closure");
      if (errors.length) {
        const omitted = errors.length > 20 ? `\n(+${errors.length - 20} more)` : "";
        this.error(errors.slice(0, 20).join("\n") + omitted);
      }
    },
  };
}

export function checkReactChunks(webDir: string): Plugin {
  return createReactChunkCheck(resolveReactPaths(webDir));
}

function react19InternalAliases(paths: ReactPaths): Plugin {
  const reactShim = normalizeModuleId(path.join(paths.shimDir, "react.cjs"));
  const domShim = normalizeModuleId(path.join(paths.shimDir, "react-dom.cjs"));
  return {
    name: "react19-internal-aliases",
    enforce: "pre",
    resolveId(source, importer) {
      if (!importer || !paths.roots19Internal.some((root) => isWithinPath(importer, root))) return;
      const id = normalizeModuleId(source);
      if (id === "react" || id === reactShim) return paths.proxies[0];
      if (id === "react-dom" || id === domShim) return paths.proxies[1];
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
          const { app, react19 } = findEntryChunks(ctx.bundle);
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
  const paths = resolveReactPaths(webDir);
  const shim = (name: string) => normalizeModuleId(path.join(paths.shimDir, name + ".cjs"));
  const aliases = [
    {
      find: /^react-19-loader$/,
      replacement: normalizeModuleId(path.join(webDir, "src/reactOverride/react19.cjs")),
    },
    { find: /^react$/, replacement: shim("react") },
    { find: /^react\/jsx-runtime$/, replacement: shim("jsx-runtime") },
    { find: /^react\/jsx-dev-runtime$/, replacement: shim("jsx-dev-runtime") },
    { find: /^react-dom$/, replacement: shim("react-dom") },
    { find: /^react-dom\/client$/, replacement: shim("react-dom-client") },
    { find: /^react-is$/, replacement: shim("react-is") },
    { find: /^react-is-18$/, replacement: paths.resolvePackage("react-is-18") },
    { find: /^react-18$/, replacement: paths.resolvePackage("react") },
    { find: /^react-18\/jsx-runtime$/, replacement: paths.resolvePackage("react/jsx-runtime") },
    {
      find: /^react-18\/jsx-dev-runtime$/,
      replacement: paths.resolvePackage("react/jsx-dev-runtime"),
    },
    { find: /^react-dom-18$/, replacement: paths.resolvePackage("react-dom") },
    { find: /^react-dom-18\/client$/, replacement: paths.resolvePackage("react-dom/client") },
  ];
  return {
    aliases,
    plugins: [
      react19InternalAliases(paths),
      ...(command === "build" ? [createReactChunkCheck(paths)] : []),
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
      rolldownOptions: { plugins: [react19InternalAliases(paths)] },
    },
    rollupOptions: {
      preserveEntrySignatures: "allow-extension" as const,
      input: {
        index: normalizeModuleId(path.join(webDir, "index.html")),
        react19: normalizeModuleId(path.join(webDir, "src/reactOverride/react19Entry.ts")),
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
