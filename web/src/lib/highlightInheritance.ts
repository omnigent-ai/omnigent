// index.css styles the app's ::highlight() names, and the standalone app's ::selection, only
// where their tokens are set, relying on highlight inheritance (CSS Pseudo-Elements 4). Engines
// without it get data-no-highlight-inheritance on the root, which turns the per-element rules on.

const PROBE_CLASS = "highlight-inheritance-probe";
const PROBE_COLOR = "rgb(1, 2, 3)";
const PROBED_PSEUDOS = ["::selection", `::highlight(${PROBE_CLASS})`];

let inherits: boolean | undefined;

/** True when a highlight styled only on a parent reaches its child, for every probed pseudo. */
function highlightsInherit(): boolean {
  const style = document.createElement("style");
  // One rule per pseudo, so an engine that rejects one selector still parses the other.
  style.textContent = PROBED_PSEUDOS.map(
    (pseudo) => `.${PROBE_CLASS}${pseudo} { background-color: ${PROBE_COLOR}; }`,
  ).join("\n");
  const parent = document.createElement("div");
  parent.className = PROBE_CLASS;
  parent.style.cssText = "position: fixed; visibility: hidden; pointer-events: none";
  const child = parent.appendChild(document.createElement("span"));
  document.head.append(style);
  (document.body ?? document.documentElement).append(parent);
  try {
    return PROBED_PSEUDOS.every(
      (pseudo) => getComputedStyle(child, pseudo).backgroundColor === PROBE_COLOR,
    );
  } finally {
    parent.remove();
    style.remove();
  }
}

/**
 * Mark `root` (`<html>`, or the embed's scope root) with `data-no-highlight-inheritance` unless
 * the engine inherits highlights. Probes once per page load; a probe that fails marks the root.
 */
export function markMissingHighlightInheritance(root: HTMLElement): void {
  let inheritsHighlights = false;
  try {
    inherits ??= highlightsInherit();
    inheritsHighlights = inherits;
  } catch {
    // An engine that can't answer the probe keeps the per-element rules.
  }
  if (!inheritsHighlights) root.dataset.noHighlightInheritance = "true";
}
