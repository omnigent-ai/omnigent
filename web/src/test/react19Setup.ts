// The first setup file: stop before any test loads if the React 19 redirect is missing or partial.
import { createRequire } from "node:module";
import React from "react";
import { version as reactDomVersion } from "react-dom";

const require = createRequire(import.meta.url);
const testingLibraryRequire = createRequire(require.resolve("@testing-library/react"));

if (!React.version.startsWith("19.") || !reactDomVersion.startsWith("19.")) {
  throw new Error(`Vitest requires React 19: react=${React.version}, react-dom=${reactDomVersion}`);
}
// Node 22's require.resolve can skip the hook and return the installed React 18 path.
if (require(require.resolve("react")) !== React || testingLibraryRequire("react") !== React) {
  throw new Error("Vitest React redirect failed: a dependency loaded another React instance");
}
// Imported after that check: without the redirect, loading it crashes with no explanation.
const { createRoot } = await import("react-dom/client");
if (
  require(require.resolve("react-dom/client")).createRoot !== createRoot ||
  testingLibraryRequire("react-dom/client").createRoot !== createRoot
) {
  throw new Error("Vitest React redirect failed: a dependency loaded another React DOM instance");
}

// Rendering a hook proves react-dom-19's own `react` import was redirected too.
if (typeof document !== "undefined") {
  const { cleanup, render } = await import("@testing-library/react");
  const UsesState = () => {
    React.useState(null);
    return null;
  };
  render(React.createElement(UsesState)).unmount();
  cleanup();
}
