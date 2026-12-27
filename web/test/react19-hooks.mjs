// Preloaded into every Vitest worker (test.execArgv): React and React DOM resolve to the
// react-19 / react-dom-19 aliases, including from dependencies Vitest doesn't transform.
import { realpathSync, statSync } from "node:fs";
import * as nodeModule from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// A named import would fail at link time on older Node, before this message.
if (typeof nodeModule.registerHooks !== "function") {
  throw new Error(`The React 19 test redirect needs Node 22.15 or newer; found ${process.version}`);
}

const require = nodeModule.createRequire(import.meta.url);
const packageDirectory = (name) =>
  path.dirname(realpathSync(require.resolve(`${name}/package.json`)));
const reactPackages = ["react", "react-dom"].map((name) => ({
  installed: packageDirectory(name),
  alias: packageDirectory(`${name}-19`),
}));

const isWithin = (file, directory) =>
  file === directory || file.startsWith(`${directory}${path.sep}`);

function fileUrlKeepingQuery(file, originalUrl) {
  const url = pathToFileURL(file);
  const original = new URL(originalUrl);
  url.search = original.search;
  url.hash = original.hash;
  return url.href;
}

nodeModule.registerHooks({
  resolve(specifier, context, nextResolve) {
    // `react`, `react-dom` and their subpaths; not `react-router`, `react-is`, `react-markdown`.
    const aliased = specifier.replace(/^react(-dom)?(?=\/|$)/, "react$1-19");
    // Resolve aliases from here: the importing dependency can't see web's devDependencies.
    const resolved =
      aliased === specifier
        ? nextResolve(specifier, context)
        : nextResolve(aliased, { ...context, parentURL: import.meta.url });
    if (!resolved.url.startsWith("file:")) return resolved;

    const file = fileURLToPath(resolved.url);
    let realFile = file;
    try {
      realFile = realpathSync(file);
    } catch {
      // Not on disk; only the React 18 check below applies.
    }
    for (const { installed, alias } of reactPackages) {
      if (isWithin(realFile, alias)) {
        return { ...resolved, url: fileUrlKeepingQuery(realFile, resolved.url) };
      }
      if (!isWithin(realFile, installed)) continue;
      // Node 22's require.resolve can skip this hook, so an installed React 18 path still
      // arrives here. Its top-level entry files exist in the 19 package too.
      const target = path.join(alias, path.basename(realFile));
      if (
        path.dirname(realFile) === installed &&
        statSync(target, { throwIfNoEntry: false })?.isFile()
      ) {
        return { ...resolved, url: fileUrlKeepingQuery(realpathSync(target), resolved.url) };
      }
      throw new Error(
        `The React 19 test redirect can't map ${resolved.url} (imported from ${context.parentURL ?? "an unknown module"})`,
      );
    }
    return resolved;
  },
});
