import { realpathSync, statSync } from "node:fs";
import * as nodeModule from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

// Named imports would fail at link time on older Node, before this message.
if (typeof nodeModule.registerHooks !== "function") {
  throw new Error(`The React 19 test redirect needs Node 22.15 or newer; found ${process.version}`);
}
const require = nodeModule.createRequire(import.meta.url);
const packageRoots = ["react", "react-dom"].map((name) => ({
  installed: path.dirname(realpathSync(require.resolve(`${name}/package.json`))),
  alias: path.dirname(realpathSync(require.resolve(`${name}-19/package.json`))),
}));

function isWithin(file, directory) {
  return file === directory || file.startsWith(`${directory}${path.sep}`);
}

// A cached React 18 module would survive the redirect.
for (const cached of Object.keys(require.cache)) {
  let realpath;
  try {
    realpath = realpathSync(cached);
  } catch {
    continue;
  }
  if (packageRoots.some((root) => isWithin(realpath, root.installed))) {
    throw new Error(`React 19 redirect cannot run: ${cached} was loaded before the hook`);
  }
}

function resolvedUrl(file, original) {
  const url = pathToFileURL(file);
  const originalUrl = new URL(original);
  url.search = originalUrl.search;
  url.hash = originalUrl.hash;
  return url.href;
}

nodeModule.registerHooks({
  resolve(specifier, context, nextResolve) {
    const alias = specifier
      .replace(/^react(?=\/|$)/, "react-19")
      .replace(/^react-dom(?=\/|$)/, "react-dom-19");
    const resolved = nextResolve(
      alias,
      alias === specifier ? context : { ...context, parentURL: import.meta.url },
    );
    if (!resolved.url.startsWith("file:")) return resolved;

    const file = fileURLToPath(resolved.url);
    const unsupported = () =>
      new Error(
        `React 19 redirect cannot map ${resolved.url} from ${context.parentURL ?? "<unknown parent>"}`,
      );
    let realpath;
    try {
      realpath = realpathSync(file);
    } catch {
      if (packageRoots.some((root) => isWithin(file, root.installed))) throw unsupported();
      return resolved;
    }
    // Node 22 can resolve a path before the hook sees the subsequent require.
    for (const root of packageRoots) {
      if (isWithin(realpath, root.installed)) {
        const target = path.join(root.alias, path.basename(realpath));
        if (
          path.dirname(realpath) !== root.installed ||
          !statSync(realpath).isFile() ||
          !statSync(target, { throwIfNoEntry: false })?.isFile()
        ) {
          throw unsupported();
        }
        return { ...resolved, url: resolvedUrl(realpathSync(target), resolved.url) };
      }
      if (isWithin(realpath, root.alias)) {
        return { ...resolved, url: resolvedUrl(realpath, resolved.url) };
      }
    }
    return resolved;
  },
});
