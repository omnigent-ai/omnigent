// What each design tool does, apart from how it's shown: Annotate hit-tests and picks an
// element (and, on a React dev build, the component around it), then sends a request; Draw
// sends a screenshot with its marks. Page work goes through the tool's session.
import type { DesignModeElement } from "@/lib/designModePrompt";
import { designPlatform, type DesignPage, type ReactTarget } from "./designPlatform";
import { queueDesignRequest } from "./designOutbox";
import { buildAnnotatePrompt, buildDrawPrompt } from "./designPrompts";
import type { CssRect, Hit } from "./designToolsStore";
import { asReactDetails, type ReactDetails } from "./reactDetails";
import type { ToolSession } from "./toolSession";

/** The notice once a tool has handed its request to the outbox. */
export const SENDING = "Sending to agent…";
/** Annotate's notice when its request goes without the element's screenshot. */
export const SENDING_WITHOUT_SCREENSHOT =
  "Sending to agent without the element's screenshot, which couldn't be taken.";

/** Whether a Send's notice says its request was handed to the outbox. */
export const isSendingNotice = (notice: string | null) =>
  notice === SENDING || notice === SENDING_WITHOUT_SCREENSHOT;

export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** A short name for an element: its tag and the start of its text. */
export function elementTag(element: DesignModeElement): string {
  const tag = element.tag || "element";
  const text = (element.text ?? "").replace(/\s+/g, " ").trim();
  return text ? `${tag} "${text.length > 28 ? `${text.slice(0, 27)}…` : text}"` : tag;
}

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

/** A hit test's reply, checked: it comes from the page. */
export function asHit(value: unknown): Hit | null {
  if (!value || typeof value !== "object") return null;
  const { element, rect } = value as { element?: unknown; rect?: Partial<CssRect> };
  if (!element || typeof element !== "object" || !rect) return null;
  if (![rect.x, rect.y, rect.width, rect.height].every(isFiniteNumber)) return null;
  // Keep only the string fields the prompt and the tag read.
  const fields = Object.entries(element).filter(([, field]) => typeof field === "string");
  const { key } = value as { key?: unknown };
  return {
    element: Object.fromEntries(fields) as DesignModeElement,
    rect: rect as CssRect,
    ...(typeof key === "string" ? { key } : {}),
  };
}

/** The line Annotate's block gets when it goes without the element's screenshot. */
const NO_SCREENSHOT_LINE = "Screenshot: none attached (it couldn't be taken)";

/** The longest Annotate waits for its element's screenshot before sending without it. */
const ELEMENT_SHOT_MS = 5000;

// ── React ────────────────────────────────────────────────

/** The session's page, where it can be had; null (and nothing asked) otherwise. */
async function pageOf(session: ToolSession): Promise<DesignPage | null> {
  try {
    const page = await designPlatform(session.tabId).page(session.tabId);
    return typeof page === "string" ? null : page;
  } catch {
    return null;
  }
}

/** The longest React reply read (a real one is a few KB, page details included). */
export const REACT_REPLY_MAX = 64 * 1024;
/** A step-out reply: React's part (up to the cap) beside the page's DOM description of it. */
export const PARENT_REPLY_MAX = REACT_REPLY_MAX + 8 * 1024;

/**
 * What the page's React says about `target`, asked of the page directly rather than through
 * the session's queue (reading source maps takes a moment). Null without React, or where the
 * platform can't ask.
 */
export async function askReact(
  session: ToolSession,
  target: ReactTarget,
  options?: { brief: true },
): Promise<ReactDetails | null> {
  const page = await pageOf(session);
  if (!page?.react) return null;
  try {
    const answer = options ? await page.react(target, options) : await page.react(target);
    // The page writes the reply: one too large to be a real one isn't parsed at all.
    if (answer.length > REACT_REPLY_MAX) return null;
    return asReactDetails(JSON.parse(answer));
  } catch {
    return null;
  }
}

// ── Annotate ─────────────────────────────────────────────

/** The element at `(x, y)` in the page's viewport, or null. */
export async function hitAt(session: ToolSession, x: number, y: number): Promise<Hit | null> {
  try {
    return asHit(JSON.parse(await session.run((page) => page.hitTest(x, y))));
  } catch {
    return null;
  }
}

/** Annotate: the React component names round hovered element `key`, for the outline's tag. */
export const hoveredComponents = (session: ToolSession, key: string) =>
  askReact(session, { key }, { brief: true });

/**
 * Pick the element at `(x, y)`: what's under the click itself, as hover replies can lag.
 * `hovered`, the outline shown, lends its React names to a pick of the same element until
 * the pick's own lookup lands.
 */
export async function pickElement(
  session: ToolSession,
  x: number,
  y: number,
  hovered?: Hit | null,
): Promise<void> {
  if (session.state().picked) return;
  const hit = await hitAt(session, x, y);
  // Another click's reply may have picked one meanwhile: keep it, with what's typed for it.
  if (!hit || session.state().picked) return;
  const seen = hit.key !== undefined && hovered?.key === hit.key ? hovered.react : undefined;
  const picked: Hit = { ...hit, at: { x, y }, ...(seen ? { react: seen } : {}) };
  session.edit({ picked });
  if (hit.key === undefined) return;
  const lookup = askReact(session, { key: hit.key });
  lookups.set(session, { key: hit.key, lookup });
  const react = await lookup;
  // Only for the pick it was asked about (stepping out may have replaced it).
  if (react && session.state().picked === picked) session.edit({ picked: { ...picked, react } });
}

/** Each session's pick lookup still running or done, for Send to wait for. */
const lookups = new WeakMap<ToolSession, { key: string; lookup: Promise<ReactDetails | null> }>();

/** How long Send waits for the pick's React lookup (its sources take a couple of seconds). */
const REACT_LATE_MS = 3000;

/** The picked element's React details, if its own lookup answers in time; else null. */
async function lateReact(session: ToolSession, picked: Hit): Promise<ReactDetails | null> {
  const pending = lookups.get(session);
  if (!pending || pending.key !== picked.key) return null;
  try {
    return await withDeadline(pending.lookup, REACT_LATE_MS);
  } catch {
    return null;
  }
}

/** Annotate: whether React said there's a component around the pick to step out to. */
export const canPickEnclosingComponent = (picked: Hit | null) => picked?.react?.enclosing === true;

const steppingOut = new WeakSet<ToolSession>();

/** The same picked element: its React details can arrive meanwhile, as a new object. */
const samePick = (now: Hit | null, was: Hit) => now !== null && now.key === was.key;

/** Annotate: a step out to the parent component is under way (Send waits for it). */
export const isSteppingOut = (session: ToolSession) => steppingOut.has(session);

/**
 * Annotate: pick the React component around the picked element instead; false if there's
 * none, or the page couldn't. One step at a time, each from where the last one landed.
 */
export async function pickEnclosingComponent(session: ToolSession): Promise<boolean> {
  const current = session.state().picked;
  if (!current?.key || !canPickEnclosingComponent(current) || steppingOut.has(session)) {
    return false;
  }
  // Marked before the first await, so a second call meanwhile is refused.
  steppingOut.add(session);
  try {
    const page = await pageOf(session);
    if (!page?.reactParent || !samePick(session.state().picked, current)) return false;
    const raw = await page.reactParent(current.key);
    if (raw.length > PARENT_REPLY_MAX) return false;
    const reply: unknown = JSON.parse(raw);
    const hit = asHit(reply);
    // The parent has no point of its own, so only its key can find it again.
    if (!hit?.key || !samePick(session.state().picked, current)) return false;
    const react = asReactDetails((reply as { react?: unknown }).react);
    return session.edit({ picked: react ? { ...hit, react } : hit });
  } catch {
    return false;
  } finally {
    steppingOut.delete(session);
  }
}

const ELEMENT_FIELDS = ["tag", "id", "classes", "text", "testId", "ariaLabel", "role"] as const;

/**
 * Where the picked element is now (the page can have moved it): the element under the
 * point it was picked at, if that's still the one picked; else null.
 */
async function pickedRectNow(session: ToolSession, picked: Hit): Promise<CssRect | null> {
  // A component stepped out to has no point of its own: it's found by its key.
  if (!picked.at) return picked.key ? elementRectNow(session, picked.key) : null;
  const now = await hitAt(session, picked.at.x, picked.at.y);
  if (!now) return null;
  const same =
    (now.key ?? "") === (picked.key ?? "") &&
    ELEMENT_FIELDS.every((field) => (now.element[field] ?? "") === (picked.element[field] ?? ""));
  return same ? now.rect : null;
}

/** Where element `key` is now, where the platform can say; null otherwise. */
async function elementRectNow(session: ToolSession, key: string): Promise<CssRect | null> {
  try {
    const raw = await session.run((page) => page.elementRect?.(key) ?? Promise.resolve("null"));
    if (raw.length > REACT_REPLY_MAX) return null;
    const answer: unknown = JSON.parse(raw);
    if (!answer || typeof answer !== "object") return null;
    const { x, y, width, height } = answer as Partial<CssRect>;
    return isFiniteNumber(x) && isFiniteNumber(y) && isFiniteNumber(width) && isFiniteNumber(height)
      ? { x, y, width, height }
      : null;
  } catch {
    return null;
  }
}

/**
 * Hand Annotate's request, with a screenshot of the element where it can still be found,
 * to the outbox and close; the notice to show (saying when it goes without one), or null.
 */
export async function sendAnnotation(session: ToolSession): Promise<string | null> {
  const current = session.state();
  if (current.tool !== "annotate" || !current.picked || !current.request.trim()) return null;
  if (steppingOut.has(session)) return null;
  const { picked, request } = current;
  // Frozen while it's taken, so what's sent is what was asked.
  if (!session.begin("preparing")) return null;
  // Waited on beside the screenshot, not after it: the lookup is already running.
  const lateLookup = lateReact(session, picked);
  const rect = await pickedRectNow(session, picked);
  if (session.isEnded) return null;
  const files: File[] = [];
  try {
    const shoot = designPlatform(session.tabId).capture.element;
    if (rect) files.push(await withDeadline(shoot(session.tabId, rect), ELEMENT_SHOT_MS));
  } catch {
    // Sent without it (it failed, or took too long).
  }
  if (session.isEnded) return null;
  // What the pick's own full lookup said, if it was still running when Send was pressed.
  const late = await lateLookup;
  if (session.isEnded) return null;
  const prompt = buildAnnotatePrompt(picked.element, late ?? picked.react, request);
  queueDesignRequest({
    tabId: session.tabId,
    label: `Annotate ${elementTag(picked.element)}`,
    tool: "annotate",
    // Without one, the block ends by saying so (its fields can't hold a line break).
    text: files.length > 0 ? prompt : prompt.replace(/\n---$/, `\n${NO_SCREENSHOT_LINE}\n---`),
    ...(files.length > 0 ? { files } : {}),
  });
  session.close();
  return files.length > 0 ? SENDING : SENDING_WITHOUT_SCREENSHOT;
}

/** `promise`, or a rejection once `ms` have passed without it. */
function withDeadline<T>(promise: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error("took too long")), ms);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

// ── Draw ─────────────────────────────────────────────────

const marks = (count: number) => `${count} ${count === 1 ? "mark" : "marks"}`;

/**
 * Freeze the drawing, screenshot the page with its marks, hand both to the outbox and
 * close. The notice to show, or null (nothing to send, or closed while capturing).
 */
export async function sendDrawing(session: ToolSession, url: string): Promise<string | null> {
  if (session.state().shapes.length === 0 || !session.begin("preparing")) return null;
  // Frozen from here: these are what the screenshot shows, never a stroke still in progress.
  const { note, shapes } = session.state();
  let file: File;
  try {
    file = await designPlatform(session.tabId).capture.screenshot(session.tabId, shapes);
  } catch (error) {
    return session.settle() ? errorText(error) : null;
  }
  // Closed while capturing: send nothing.
  if (session.isEnded) return null;
  queueDesignRequest({
    tabId: session.tabId,
    label: `Draw: ${note.trim() || marks(shapes.length)}`,
    tool: "draw",
    text: buildDrawPrompt(note, url),
    files: [file],
  });
  session.close();
  return SENDING;
}
