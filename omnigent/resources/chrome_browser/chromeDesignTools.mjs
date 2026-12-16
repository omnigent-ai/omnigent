// The Chrome browser tab's own design-tool page scripts. The runner
// (omnigent/runner/chrome_browser_design.py) loads this file's body after the desktop app's
// designToolsPage.mjs, in one scope of an isolated world, so DESCRIBE_JS, KEY_JS and DEEP_JS
// below are that file's. Each builder returns a script for the runner to run; what a script
// returns is the page's own data, so treat it as untrusted.

/** Tags that mark up words or an icon inside an element, rather than being one to change. */
const INNER_TAGS = [
  "SPAN", "B", "I", "EM", "STRONG", "SMALL", "ABBR", "CODE", "KBD", "MARK", "SUB", "SUP",
  "U", "S", "Q", "CITE", "DFN", "VAR", "SAMP", "TIME", "DATA", "FONT", "BR", "WBR",
];
/** How far out from the hit to look for the element that holds it. */
const MAX_HOPS = 6;
/** The longest a component name may be, and how many are kept. */
const NAME_MAX = 60;
const NAMES_MAX = 8;

// The events the page's own world answers component questions on (COMPONENT_PROBE_JS).
const QUERY_EVENT = "omnigent:component-query";
const REPLY_EVENT = "omnigent:component-reply";

// In-page JS defining `meaningful(el)`: el, or the element holding it when el is the markup
// of words or an icon (a span in a button, an SVG path), out to a few steps. An element that
// names itself (an id, test id, role or label) is the one meant.
const MEANINGFUL_JS =
  `const meaningful = (start) => { const inner = new Set(${JSON.stringify(INNER_TAGS)}); ` +
  `let el = start; for (let hop = 0; hop < ${MAX_HOPS}; hop++) { const up = el.parentElement; ` +
  "if (!up || up === document.body || up === document.documentElement) break; " +
  "const named = el.id || el.getAttribute('data-testid') || el.getAttribute('role') || el.getAttribute('aria-label'); " +
  "if (named || !(el instanceof SVGElement || inner.has(el.tagName))) break; el = up; } return el; }; ";

/**
 * The element meant at a viewport point: JSON `{ element, rect, key }`, or JSON null. As the
 * desktop's `hitTestScript`, but out of the markup of words or an icon to what holds it.
 */
export function meaningfulHitTestScript(x, y) {
  return (
    `(() => { ${DESCRIBE_JS}${KEY_JS}${DEEP_JS}${MEANINGFUL_JS}` +
    `const hit = at(${Number(x)}, ${Number(y)}); const el = hit && meaningful(hit); ` +
    "if (!el || el === document.documentElement || el === document.body) return JSON.stringify(null); " +
    "const r = el.getBoundingClientRect(); " +
    "return JSON.stringify({ element: describe(el), rect: { x: r.left, y: r.top, width: r.width, height: r.height }, key: keyOf(el) }); })()"
  );
}

// In-page JS defining `componentNames(el)`: the names of the components that rendered el, the
// nearest first, asked of the page's own world, where its framework keeps them. Only names
// that look like one are kept; a node with none is asked again next time (it may hydrate).
const NAMES_JS =
  "const componentNames = (el) => { const cache = window.omnigentComponentNames || " +
  "(window.omnigentComponentNames = new WeakMap()); const known = cache.get(el); if (known) return known; " +
  "let reply = null; const hear = (event) => { if (reply === null && typeof event.detail === 'string') reply = event.detail; }; " +
  `window.addEventListener(${JSON.stringify(REPLY_EVENT)}, hear, true); ` +
  `try { el.dispatchEvent(new CustomEvent(${JSON.stringify(QUERY_EVENT)}, { composed: true })); } ` +
  `finally { window.removeEventListener(${JSON.stringify(REPLY_EVENT)}, hear, true); } ` +
  "let names = []; try { const said = JSON.parse(reply); if (Array.isArray(said)) names = said.filter((name) => " +
  `typeof name === 'string' && name.length <= ${NAME_MAX} && /^[A-Za-z_$][\\w$.:-]*$/.test(name)).slice(0, ${NAMES_MAX}); } ` +
  "catch (error) { names = []; } if (names.length > 0) cache.set(el, names); return names; }; ";

/** The components round element `key` (KEY_JS's): JSON `{ components }`, or JSON null. */
export function componentsScript(key) {
  return (
    `(() => { ${NAMES_JS}const byKey = window.omnigentElementByKey; ` +
    `const ref = byKey && byKey.get(${JSON.stringify(String(key))}); const el = ref && ref.deref(); ` +
    "if (!el || !el.isConnected) return JSON.stringify(null); const names = componentNames(el); " +
    "return JSON.stringify(names.length > 0 ? { components: names } : null); })()"
  );
}

/**
 * For the page's own world, where React keeps an element's fiber (`__reactFiber$…`, or
 * `__reactInternalInstance$…` before React 17) on the node: answers each component question
 * with the names of the components round its target, the nearest first, as a JSON string (an
 * object wouldn't cross to the tools' world). Only a development build is named, as the
 * desktop's bridge does: its fibers carry `_debugOwner`, and a production build's names are
 * mangled ("Xe"), which would mislead the agent. The target is the event's first node, inside
 * any open shadow root, not the host it's retargeted to. Run once per document, the first time
 * Annotate asks there. ES5, and nothing kept but its listener.
 */
export const COMPONENT_PROBE_JS =
  "(function () { if (window.__omnigentComponentProbe) return; " +
  "Object.defineProperty(window, '__omnigentComponentProbe', { value: true }); " +
  "var skip = /(Provider|Consumer|Context|Boundary|Fragment|Suspense|StrictMode|Profiler)$/; " +
  "var named = /^[A-Z][\\w$.]+$/; " +
  "function fiberOf(node) { var keys = Object.keys(node); for (var i = 0; i < keys.length; i++) { " +
  "if (keys[i].indexOf('__reactFiber$') === 0 || keys[i].indexOf('__reactInternalInstance$') === 0) return node[keys[i]]; } " +
  "return null; } " +
  // forwardRef keeps the component in `render`, memo in `type`.
  "function nameOf(type, depth) { if (!type || depth > 3) return null; " +
  "if (typeof type === 'function') return type.displayName || type.name || null; " +
  "if (typeof type === 'object') return type.displayName || nameOf(type.render, depth + 1) || nameOf(type.type, depth + 1); " +
  "return null; } " +
  `window.addEventListener(${JSON.stringify(QUERY_EVENT)}, function (event) { var names = []; ` +
  "try { var path = typeof event.composedPath === 'function' ? event.composedPath() : []; " +
  "var node = path[0] || event.target; var fiber = null; " +
  "for (var step = 0; node && step < 25 && !fiber; step++, node = node.parentNode || node.host) fiber = fiberOf(node); " +
  "if (fiber && !('_debugOwner' in fiber)) fiber = null; " +
  `for (var hop = 0; fiber && hop < 400 && names.length < ${NAMES_MAX}; hop++, fiber = fiber['return']) { ` +
  "var name = nameOf(fiber.type, 0); " +
  "if (typeof name === 'string' && named.test(name) && !skip.test(name) && names.indexOf(name) < 0) names.push(name); } " +
  "} catch (error) { names = []; } " +
  `window.dispatchEvent(new CustomEvent(${JSON.stringify(REPLY_EVENT)}, { detail: JSON.stringify(names) })); }, true); })()`;
