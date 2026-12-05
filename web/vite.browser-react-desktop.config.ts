// Builds the Browser design tools' React bridge (src/components/BrowserPane/designTools/
// pageReact/bridge.ts) as one standalone script into the desktop app (electron/browser-react/),
// which electron-builder ships. Main runs it in a React page's own world; the app never imports it.
import path from "node:path";
import { defineConfig, type Plugin } from "vite";

const ENTRY = path.resolve(__dirname, "src/components/BrowserPane/designTools/pageReact/bridge.ts");
const EMPTY = "\0omnigent-browser-react-empty";
// bippy's `useFiber` hook (never called here) names these; the page's React isn't ours.
const EMPTY_MODULE =
  "export const useEffect = undefined, useReducer = undefined, useRef = undefined;";

/**
 * bippy's main entry imports React (for a hook the bridge doesn't use) and installs a React
 * DevTools hook on import. The page has its own React and hook, so both resolve to nothing.
 */
function withoutPageSideEffects(): Plugin {
  let stubbedHook = false;
  return {
    name: "omnigent-browser-react-empty-imports",
    enforce: "pre",
    resolveId(source, importer) {
      if (source === "react") return EMPTY;
      if (source.endsWith("install-hook-only.js") && importer?.includes("bippy")) {
        stubbedHook = true;
        return EMPTY;
      }
      return null;
    },
    load(id) {
      return id === EMPTY ? EMPTY_MODULE : null;
    },
    buildEnd() {
      // A bippy that imports its hook installer another way would put a hook in the page.
      if (!stubbedHook) this.error("bippy's DevTools hook installer was not stubbed out");
    },
  };
}

export default defineConfig({
  publicDir: false,
  logLevel: "warn",
  plugins: [withoutPageSideEffects()],
  build: {
    outDir: path.resolve(__dirname, "electron/browser-react"),
    emptyOutDir: true,
    copyPublicDir: false,
    // Runs only in Electron's bundled Chromium, so es2020 is safe.
    target: "es2020",
    minify: true,
    sourcemap: false,
    lib: {
      entry: ENTRY,
      formats: ["iife"],
      name: "omnigentBrowserReact",
      fileName: () => "omnigent-browser-react.js",
    },
  },
});
