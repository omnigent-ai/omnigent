// index.css styles ::selection and the app's ::highlight() names only where their tokens are set,
// relying on highlight inheritance (CSS Pseudo-Elements 4). Where that can't be relied on, the
// root gets data-no-highlight-inheritance, which turns the per-element rules back on.

const PROBE_CLASS = "highlight-inheritance-probe";
const PROBE_COLOR = "rgb(1, 2, 3)";
const PROBED_PSEUDOS = ["::selection", `::highlight(${PROBE_CLASS})`];
const HIDDEN = "position: fixed; visibility: hidden; pointer-events: none";
// Text-bearing tags a page's own `tag::selection` rule might target.
const PAGE_PROBE_TAGS = [
  "div",
  "span",
  "p",
  "a",
  "li",
  "pre",
  "code",
  "td",
  "h1",
  "h2",
  "h3",
  "button",
  "label",
  "input",
  "textarea",
];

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
  parent.style.cssText = HIDDEN;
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
 * True when a rule elsewhere on the page styles ::selection on `root`'s descendants directly,
 * which beats the value they would inherit. Rules keyed on a descendant's own class, attribute
 * or state (`.prose ::selection`, `[data-x]::selection`) aren't seen.
 */
function pageRestylesSelection(root: HTMLElement): boolean {
  const themed = document.createElement("span");
  themed.style.cssText =
    "background-color: var(--selection-background); color: var(--selection-foreground)";
  const probes = PAGE_PROBE_TAGS.map((tag) => document.createElement(tag));
  const box = document.createElement("div");
  box.style.cssText = HIDDEN;
  box.append(themed, ...probes);
  root.append(box);
  try {
    const { backgroundColor, color } = getComputedStyle(themed);
    return probes.some((probe) => {
      const selection = getComputedStyle(probe, "::selection");
      return selection.backgroundColor !== backgroundColor || selection.color !== color;
    });
  } finally {
    box.remove();
  }
}

/**
 * Mark `root` (`<html>`, or the embed's scope root) with `data-no-highlight-inheritance` unless
 * the engine inherits highlights and nothing on the page restyles `root`'s selections. The
 * engine is probed once per page load; a probe that fails marks the root.
 */
export function markMissingHighlightInheritance(root: HTMLElement): void {
  let reliable = false;
  try {
    inherits ??= highlightsInherit();
    reliable = inherits && !pageRestylesSelection(root);
  } catch {
    // An engine that can't answer the probe keeps the per-element rules.
  }
  if (!reliable) root.dataset.noHighlightInheritance = "true";
}
