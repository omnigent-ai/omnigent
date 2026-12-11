// What a React dev build says about an element the Browser design tools hold: its components,
// where its JSX is written, and the component around it, read by the page's React bridge
// (web/src/components/BrowserPane/designTools/pageReact/bridge.ts). The page's data: untrusted.
import { DESCRIBE_JS, KEY_JS } from "./designToolsPage.mjs";

// The tools hold their elements in an isolated world and React's data is in the page's own:
// an element crosses by a one-time attribute, set in one world and taken off in the other.
/** The attribute an element carries while it crosses between worlds: one per lookup, so two lookups on an element don't displace each other. */
const MARK = "data-omnigent-react-";
const markAttr = (mark) => `${MARK}${mark}`;
/** How far up from an element to look for the node React rendered it with. */
const FIBER_STEPS = 25;

/** The longest React reply read from the page (a real one is a few KB). */
export const REACT_REPLY_MAX = 64 * 1024;
// A parent pick's whole reply: React's part (up to the cap) beside the tools' own DOM hit.
export const PARENT_REPLY_MAX = REACT_REPLY_MAX + 8 * 1024;

const markSelector = (mark) => JSON.stringify(`[${markAttr(mark)}]`);

/**
 * In-page JS defining `allMarked(selector)`: the matches in the document, or, when it has none,
 * those in its open shadow roots (scanning every element for one is what a hover shouldn't pay).
 */
const MARKED_JS =
  "const allMarked = (selector) => { const first = document.querySelector(selector); " +
  "if (first) return [first]; const found = []; const roots = [document]; " +
  "while (roots.length > 0) { const root = roots.pop(); found.push(...root.querySelectorAll(selector)); " +
  "for (const el of root.querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot); } " +
  "return found; }; ";
/** In-page JS: the first element marked `mark`, or null. */
const markedJs = (mark) => `(allMarked(${markSelector(mark)})[0] || null)`;

/** A target, checked: Annotate's element by its hit's key (`{ key }`); null for anything else. */
export function asReactTarget(value) {
  if (!value || typeof value !== "object") return null;
  const { key } = value;
  return typeof key === "string" && /^e\d{1,15}$/.test(key) ? { key } : null;
}

/** In-page JS defining `elementOfKey(key)`: the element the tools keyed so, if it's still on the page. */
const BY_KEY_JS =
  "const elementOfKey = (key) => { const byKey = window.omnigentElementByKey; " +
  "const ref = byKey && byKey.get(key); const el = ref && ref.deref(); " +
  "return el && el.isConnected ? el : null; }; ";

/** In-page JS defining `target`: `{ el }` for a checked target, or null. */
function targetJs(target) {
  return `${BY_KEY_JS}const found = elementOfKey(${JSON.stringify(target.key)}); const target = found ? { el: found } : null; `;
}

// ── In the tools' world ──────────────────────────────────

/** Mark `target`'s element with `mark`: JSON `true`, or null when it's gone. */
export function reactMarkScript(target, mark) {
  return (
    `(() => { ${targetJs(target)}if (!target) return 'null'; ` +
    `target.el.setAttribute(${JSON.stringify(markAttr(mark))}, ''); ` +
    "return 'true'; })()"
  );
}

/** Take the element marked `mark` as the tools' own: JSON `{ element, rect, key }`, or null. */
export function reactTakeScript(mark) {
  return (
    `(() => { ${DESCRIBE_JS}${KEY_JS}${MARKED_JS}const el = ${markedJs(mark)}; ` +
    `if (!el) return 'null'; el.removeAttribute(${JSON.stringify(markAttr(mark))}); const r = el.getBoundingClientRect(); ` +
    "return JSON.stringify({ element: describe(el), rect: { x: r.left, y: r.top, width: r.width, height: r.height }, key: keyOf(el) }); })()"
  );
}

/** Take `mark` off wherever it still is (a lookup that stopped partway). */
export function reactUnmarkScript(mark) {
  return (
    `(() => { ${MARKED_JS}for (const el of allMarked(${markSelector(mark)})) ` +
    `el.removeAttribute(${JSON.stringify(markAttr(mark))}); return ''; })()`
  );
}

/** Where the element keyed `key` is now: JSON `{ x, y, width, height }` in the viewport, or null. */
export function elementRectScript(key) {
  return (
    `(() => { ${BY_KEY_JS}const el = elementOfKey(${JSON.stringify(key)}); if (!el) return 'null'; ` +
    "const r = el.getBoundingClientRect(); " +
    "return JSON.stringify({ x: r.left, y: r.top, width: r.width, height: r.height }); })()"
  );
}

// ── In the page's world ──────────────────────────────────

/** In-page JS defining `marked`, the element marked `mark` (its mark taken off), or null. */
const takeMarkedJs = (mark) =>
  `${MARKED_JS}const marked = ${markedJs(mark)}; ` +
  `if (marked) marked.removeAttribute(${JSON.stringify(markAttr(mark))}); `;

/** In-page JS defining `bridge()`: the page's React bridge once it's loaded, else null. */
const BRIDGE_JS =
  "const bridge = () => { const found = Object.getOwnPropertyDescriptor(window, 'omnigentReact'); " +
  "return found && found.value && found.value.version === 1 ? found.value : null; }; ";

/**
 * Whether a React dev build rendered the element marked `mark`: `ready` (its bridge is
 * loaded), `load` (it isn't yet), or `none` (no React, or a production build: the mark comes
 * off). React sets its fiber on the DOM nodes it renders; dev fibers carry `_debugOwner`.
 */
export function reactProbeScript(mark) {
  return (
    `(() => { ${BRIDGE_JS}${MARKED_JS}const el = ${markedJs(mark)}; if (!el) return 'none'; ` +
    "const fiberOf = (node) => { for (const key of Object.keys(node)) " +
    "if (key.startsWith('__reactFiber$') || key.startsWith('__reactInternalInstance$')) return node[key]; return null; }; " +
    "let node = el; let fiber = null; " +
    `for (let step = 0; node && step < ${FIBER_STEPS} && !fiber; step++, node = node.parentElement) fiber = fiberOf(node); ` +
    "if (!fiber || typeof fiber !== 'object' || !('_debugOwner' in fiber)) { " +
    `el.removeAttribute(${JSON.stringify(markAttr(mark))}); return 'none'; } ` +
    "return bridge() ? 'ready' : 'load'; })()"
  );
}

/**
 * What React says about the element marked `mark` (JSON), or null; `brief` asks only for
 * names (no sources: hovering).
 */
export function reactDescribeScript(mark, brief = false) {
  const optionsJs = brief === true ? ", { brief: true }" : "";
  return (
    `(async () => { ${BRIDGE_JS}${takeMarkedJs(mark)}const react = bridge(); ` +
    "if (!marked || !react) return 'null'; " +
    `const json = JSON.stringify(await react.describe(marked${optionsJs})); ` +
    `return typeof json !== 'string' || json.length > ${REACT_REPLY_MAX} ? 'null' : json; })()`
  );
}

/**
 * The React component around the element marked `mark`: its top-level element, marked
 * `upMark` for the tools' world to take, with what React says about it (JSON), or null.
 */
export function reactParentScript(mark, upMark) {
  return (
    `(async () => { ${BRIDGE_JS}${takeMarkedJs(mark)}const react = bridge(); ` +
    "if (!marked || !react) return 'none'; const up = react.enclosingComponentElement(marked); " +
    `if (!up) return 'none'; up.setAttribute(${JSON.stringify(markAttr(upMark))}, ''); ` +
    "const json = JSON.stringify(await react.describe(up)); " +
    `return typeof json !== 'string' || json.length > ${REACT_REPLY_MAX} ? 'null' : json; })()`
  );
}

// ── Lookups, across both worlds ──────────────────────────

/**
 * @typedef {object} ReactWorlds
 * @property {(code: string) => Promise<unknown>} tools  Run `code` where the tools hold their elements.
 * @property {(code: string) => Promise<unknown>} page   Run `code` in the page's own world.
 * @property {() => Promise<boolean>} load               Load the bridge into the page's world.
 */

/** A random mark: 32 hex digits. */
const newMark = () =>
  Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");

const parsed = (answer) => (typeof answer === "string" ? JSON.parse(answer) : null);

/**
 * Mark `target`, then find React behind it, loading the bridge if needed: true, or null.
 * `left.mark` says whether the mark may still be on the page: the page's own scripts take it
 * off as they start, so a lookup that finishes has nothing to clean up (and doesn't scan the
 * page, shadow roots included, for it).
 */
async function reach(target, worlds, mark, left) {
  // Owed from here: a marking script that runs late, after this gives up, still leaves its mark.
  left.mark = true;
  const marked = parsed(await worlds.tools(reactMarkScript(target, mark)));
  if (!marked) {
    left.mark = false;
    return null;
  }
  const probe = await worlds.page(reactProbeScript(mark));
  // The probe took the mark off a page without React.
  if (probe === "none") left.mark = false;
  if (probe === "load" ? !(await worlds.load()) : probe !== "ready") return null;
  return marked;
}

/**
 * What React says about `target` (a checked target): JSON, or "null". `brief` (hovering)
 * is only the component names, without waiting on sources.
 */
export async function reactDetails(target, worlds, { brief = false } = {}) {
  const mark = newMark();
  const left = { mark: false };
  try {
    const marked = await reach(target, worlds, mark, left);
    if (!marked) return "null";
    const answer = await worlds.page(reactDescribeScript(mark, brief === true));
    // Its script took the mark off as it started.
    left.mark = false;
    return typeof answer === "string" ? answer : "null";
  } finally {
    if (left.mark) await worlds.tools(reactUnmarkScript(mark)).catch(() => undefined);
  }
}

/**
 * Annotate: the React component around element `key`, as the tools' own element: JSON
 * `{ element, rect, key, react }`, or "null" where there's nothing further out.
 */
export async function reactParent(key, worlds) {
  const mark = newMark();
  const upMark = newMark();
  const left = { mark: false };
  let upLeft = false;
  try {
    if (!(await reach({ key }, worlds, mark, left))) return "null";
    // The page's script may mark the component before it fails or finds its answer too large.
    upLeft = true;
    const said = await worlds.page(reactParentScript(mark, upMark));
    left.mark = false;
    // Nothing was marked: no cleanup to do (it would scan the whole document for the mark).
    if (said === "none") {
      upLeft = false;
      return "null";
    }
    // The page writes React's part, so it's capped; the DOM hit beside it is the tools' own.
    if (typeof said === "string" && said.length > REACT_REPLY_MAX) return "null";
    const react = parsed(said);
    if (!react) return "null";
    const up = parsed(await worlds.tools(reactTakeScript(upMark)));
    upLeft = false;
    return up ? JSON.stringify({ ...up, react }) : "null";
  } finally {
    if (left.mark) await worlds.tools(reactUnmarkScript(mark)).catch(() => undefined);
    if (upLeft) await worlds.tools(reactUnmarkScript(upMark)).catch(() => undefined);
  }
}
