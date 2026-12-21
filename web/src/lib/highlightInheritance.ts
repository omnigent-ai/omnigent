// index.css styles ::selection and the app's ::highlight() names on the theme
// roots only, relying on highlight inheritance (CSS Pseudo-Elements 4) to reach
// every element. Engines without it style a highlight only where its rule
// matches, so they get the per-element rules gated on this attribute.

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
 * Mark `root` (`<html>`, or the embed's scope root) with
 * `data-no-highlight-inheritance` when the engine lacks highlight inheritance,
 * or when it can't be confirmed. Probes once per page load.
 */
export function markMissingHighlightInheritance(root: HTMLElement): void {
  inherits ??= highlightsInherit();
  if (!inherits) root.dataset.noHighlightInheritance = "true";
}
