// Runs in the Browser tab's page, not in the app: main loads it into a React page on demand
// (vite.browser-react-desktop.config.ts builds it on its own), and page scripts call
// `window.omnigentReact`. bippy reads React's dev data; it never instruments React.
import {
  type Fiber,
  getDisplayName,
  getFiberFromHostInstance,
  isCompositeFiber,
  isHostFiber,
} from "bippy";
import { getSource, normalizeFileName } from "bippy/source";
import type { ReactSource } from "../core/reactDetails";

/** What the page's React knows about an element. */
export interface ReactDetails {
  /** Component names, the nearest first. */
  components: string[];
  /** Where the element's own JSX is written. */
  source?: ReactSource;
  /** Where the nearest component is rendered (its JSX in the parent). */
  componentSource?: ReactSource;
  /** Markup React didn't render itself: where its nearest React-rendered container is written. */
  containerSource?: ReactSource;
  /** The nearest React `key` (list items rendered by `.map()` have one). */
  key?: string;
  /** There's a component further out to step to (see `enclosingComponentElement`). */
  enclosing?: true;
  /** The element is markup React didn't render (raw HTML, nodes other code added). */
  outsideReact?: true;
  /** What the page itself says about the element (`window.omnigentPageDetails`), as it said it. */
  page?: unknown;
}

const MAX_COMPONENTS = 8;
const MAX_DOM_STEPS = 25;
const SOURCE_TIMEOUT_MS = 2500;
/** Components crossed looking for a key, so a route's key far above isn't reported. */
const KEY_COMPONENT_DEPTH = 4;
/** Longer than the app shows, so it can still say a key was cut; no longer than a reply holds. */
const KEY_CUT = 1000;
const NAME_CUT = 200;

/** Production React builds have no dev data (no `_debugOwner`), so nothing to tell. */
const isDevFiber = (fiber: Fiber) => "_debugOwner" in fiber;

/**
 * The fiber React rendered `el` with; or, for markup React didn't render itself (raw
 * HTML, nodes added by other code), the nearest ancestor's, marked `inside`.
 */
function hostFiberOf(el: Element): { fiber: Fiber; inside: boolean } | null {
  let node: Element | null = el;
  for (let step = 0; node && step < MAX_DOM_STEPS; step++, node = node.parentElement) {
    const fiber = getFiberFromHostInstance(node);
    if (fiber) return isDevFiber(fiber) ? { fiber, inside: node !== el } : null;
  }
  return null;
}

/** A component name worth showing (not starting lowercase, as components don't). */
function componentName(fiber: Fiber): string | null {
  if (!isCompositeFiber(fiber)) return null;
  const name = getDisplayName(fiber.type);
  // Lowercase first letters are DOM tags or helpers; scripts without case all count.
  if (!name || name[0] !== name[0].toUpperCase()) return null;
  return name;
}

/** React's tag for `memo()`'s wrapper fiber, which repeats its component's name. */
const MEMO_TAG = 14;

/** The composite fibers above `fiber` with useful names, the nearest first (up to `limit`). */
function namedComponents(fiber: Fiber, limit = MAX_COMPONENTS): Fiber[] {
  const found: Fiber[] = [];
  let lastName: string | null = null;
  for (let current = fiber.return; current && found.length < limit; current = current.return) {
    const name = componentName(current);
    if (!name) continue;
    // memo()'s wrapper repeats the component it wraps; every other instance counts.
    if (!(current.tag === MEMO_TAG && name === lastName)) found.push(current);
    lastName = name;
  }
  return found;
}

async function withTimeout<T>(promise: Promise<T>, fallback: T): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise.catch(() => fallback),
      new Promise<T>((resolve) => {
        timer = setTimeout(() => resolve(fallback), SOURCE_TIMEOUT_MS);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

async function sourceOf(fiber: Fiber): Promise<ReactSource | undefined> {
  const source = await withTimeout(getSource(fiber, true), null);
  if (!source?.fileName) return undefined;
  return {
    file: normalizeFileName(source.fileName),
    ...(typeof source.lineNumber === "number" ? { line: source.lineNumber } : {}),
    ...(typeof source.columnNumber === "number" ? { column: source.columnNumber } : {}),
  };
}

/** The nearest `key` at or above `fiber`, within a few components (list items have one). */
function reactKey(fiber: Fiber): string | undefined {
  let crossed = 0;
  for (let current: Fiber | null = fiber; current; current = current.return) {
    if (current.key !== null) return String(current.key).slice(0, KEY_CUT);
    if (isCompositeFiber(current) && ++crossed > KEY_COMPONENT_DEPTH) break;
  }
  return undefined;
}

/** How long the page's own details may take: a pick shouldn't wait on a slow page. */
const PAGE_DETAILS_MS = 1000;
/** What's copied of a reply, before the app's own checks: enough for its limits, no more. */
const PAGE_LINES_MAX = 16;
const PAGE_TEXT_MAX = 1000;

/** A string cut to PAGE_TEXT_MAX, never between the halves of a surrogate pair. */
function bounded(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const cut = value.slice(0, PAGE_TEXT_MAX);
  return /[\uD800-\uDBFF]$/.test(cut) ? cut.slice(0, -1) : cut;
}

/**
 * The reply's `lines` (label and value strings), bounded; nothing else. Read
 * by index, not through its own methods (a hook's array can override `map`): plain strings.
 */
function boundedReply(said: unknown): unknown {
  if (!said || typeof said !== "object") return undefined;
  const { lines } = said as { lines?: unknown };
  const copied: { label?: string; value?: string }[] = [];
  if (Array.isArray(lines)) {
    for (let i = 0; i < Math.min(lines.length, PAGE_LINES_MAX); i++) {
      const line: unknown = lines[i];
      if (!line || typeof line !== "object") continue;
      const { label, value } = line as { label?: unknown; value?: unknown };
      copied.push({ label: bounded(label), value: bounded(value) });
    }
  }
  return { lines: copied };
}

/**
 * What the page says about `el` through `window.omnigentPageDetails(element)`, which
 * returns `{ lines: [{ label, value }] }` (or a promise of it); bounded. Nothing when
 * the page doesn't offer, throws, or answers after PAGE_DETAILS_MS.
 */
async function pageDetails(el: Element): Promise<unknown> {
  // The window's own property only: a page element with that id isn't a function.
  const offer = Object.getOwnPropertyDescriptor(window, "omnigentPageDetails")?.value;
  if (typeof offer !== "function") return undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const began = performance.now();
  try {
    const late = new Promise<undefined>((resolve) => {
      timer = setTimeout(resolve, PAGE_DETAILS_MS, undefined);
    });
    const said: unknown = await Promise.race([Promise.resolve().then(() => offer(el, {})), late]);
    // A synchronous hook keeps the timer from firing while it runs: judge by the clock.
    if (said === undefined || performance.now() - began > PAGE_DETAILS_MS) return undefined;
    return boundedReply(said);
  } catch {
    return undefined;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * What React knows about `el`. `brief` (hovering) is the names alone, at once: no sources,
 * which can take a while.
 */
async function describe(el: Element, options?: { brief?: boolean }): Promise<ReactDetails | null> {
  const host = hostFiberOf(el);
  if (!host) return null;
  const { fiber, inside } = host;
  const components = namedComponents(fiber);
  if (options?.brief === true) {
    return {
      components: components.map((component) =>
        (componentName(component) ?? "").slice(0, NAME_CUT),
      ),
      ...(inside ? { outsideReact: true as const } : {}),
      ...(enclosingComponentElement(el) ? { enclosing: true as const } : {}),
    };
  }
  const [source, componentSource, page] = await Promise.all([
    sourceOf(fiber),
    components[0] ? sourceOf(components[0]) : Promise.resolve(undefined),
    pageDetails(el),
  ]);
  const key = reactKey(fiber);
  return {
    components: components.map((component) => (componentName(component) ?? "").slice(0, NAME_CUT)),
    // Markup React didn't render has no JSX of its own: the source is its container's.
    ...(source ? (inside ? { containerSource: source } : { source }) : {}),
    ...(inside ? { outsideReact: true as const } : {}),
    ...(componentSource ? { componentSource } : {}),
    ...(key !== undefined ? { key } : {}),
    ...(enclosingComponentElement(el) ? { enclosing: true as const } : {}),
    ...(page !== undefined && page !== null ? { page } : {}),
  };
}

/** The top-level DOM nodes a fiber renders (several for a fragment), in document order. */
function hostRoots(fiber: Fiber): Element[] {
  const roots: Element[] = [];
  const visit = (current: Fiber) => {
    if (isHostFiber(current)) {
      if (current.stateNode instanceof Element) roots.push(current.stateNode);
      return;
    }
    for (let child = current.child; child; child = child.sibling) visit(child);
  };
  visit(fiber);
  return roots;
}

/**
 * The nearest component around `el` that renders more than `el`: its top-level DOM node
 * holding `el`. Picking it again steps out another component.
 */
function enclosingComponentElement(el: Element): Element | null {
  const host = hostFiberOf(el);
  if (!host) return null;
  // Every component counts here, not just the ones a prompt names.
  for (const component of namedComponents(host.fiber, Infinity)) {
    const root = hostRoots(component).find((node) => node !== el && node.contains(el));
    if (root) return root;
  }
  return null;
}

declare global {
  interface Window {
    omnigentReact?: {
      version: 1;
      describe: typeof describe;
      enclosingComponentElement: typeof enclosingComponentElement;
    };
  }
}

// Defined as the window's own property, so a page element with the same id can't stand in.
if (window.omnigentReact?.version !== 1) {
  Object.defineProperty(window, "omnigentReact", {
    value: { version: 1, describe, enclosingComponentElement },
    configurable: true,
    writable: true,
  });
}
