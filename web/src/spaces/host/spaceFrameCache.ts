// Keeps the frames of spaces the viewer left, off screen, so one they come back to shows as it
// was. A frame moves with `moveBefore`, which keeps its page loaded; without it nothing is kept.
import type { SpaceFrameProps } from "./SpaceFrame";

/** How many frames wait off screen; the least recently shown one goes first. */
export const SPACE_FRAME_CACHE_LIMIT = 4;

export interface CachedSpaceFrame {
  /** Names this frame among all kept and shown ones. */
  id: string;
  /** What a place must ask for to get this frame: the space, its revision and the viewer's access. */
  key: string;
  spaceId: string;
  /** The element the frame renders into, in a place that shows it or in the parking element. */
  host: HTMLDivElement;
  /** The props of the place that shows it, or showed it last. */
  props: SpaceFrameProps;
  /** Whether a place shows it now. */
  shown: boolean;
  /** The viewer has used its page (typed in it, say), so nothing may replace it unasked. */
  used: boolean;
  /** Its page learned that a newer revision is published, which it is told only once. */
  revisionChanged: boolean;
}

interface FrameRecord extends CachedSpaceFrame {
  /** Its page connected. One that has not would start off screen, with its first reads refused. */
  started: boolean;
  /** Its page stopped: it goes when its place does, rather than being kept. */
  stopped: boolean;
  /** Its space was deleted: it goes when its place does, whatever its page does meanwhile. */
  gone: boolean;
  /** Orders the kept frames, least recently shown first. */
  hiddenAt: number;
}

type MovableParent = HTMLElement & { moveBefore?: (node: Node, child: Node | null) => void };

let parking: MovableParent | null = null;
let records: readonly FrameRecord[] = [];
let frameCount = 0;
let hideCount = 0;
const listeners = new Set<() => void>();

function publish(next: readonly FrameRecord[]): void {
  records = next;
  for (const listener of [...listeners]) listener();
}

export function subscribeSpaceFrames(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The frames to render, shown and kept; the same array until one changes. */
export function cachedSpaceFrames(): readonly CachedSpaceFrame[] {
  return records;
}

/** Whether places hand their frames to the cache: a parking element is mounted and frames can move. */
export function spaceFrameCacheReady(): boolean {
  return parking !== null;
}

/** Whether the browser can move a frame and keep its page loaded. */
export function canMoveSpaceFrames(): boolean {
  return typeof (document.body as MovableParent).moveBefore === "function";
}

/** Moves `host` under `parent` keeping its frame's page; false when the browser refused. */
function moveKeepingPage(parent: MovableParent, host: HTMLElement): boolean {
  try {
    parent.moveBefore?.(host, null);
  } catch {
    // Either end left the page meanwhile.
    return false;
  }
  return host.parentElement === parent;
}

function remove(ids: ReadonlySet<string>): void {
  if (ids.size === 0) return;
  for (const record of records) if (ids.has(record.id)) record.host.remove();
  publish(records.filter((record) => !ids.has(record.id)));
}

/**
 * Starts keeping frames, parked under `element`; returns a function that stops and drops them.
 * Does nothing in a browser that reloads a moved frame.
 */
export function mountSpaceFrameParking(element: HTMLElement): () => void {
  if (!canMoveSpaceFrames() || parking !== null) return () => undefined;
  parking = element;
  publish(records);
  return () => {
    parking = null;
    remove(new Set(records.map((record) => record.id)));
  };
}

/**
 * Shows a frame for `key` in `slot`: the one kept for it, as the viewer left it, or else a new
 * one. Kept frames of the same space under another key (an older revision, other access) go.
 */
export function showSpaceFrame(
  key: string,
  slot: HTMLElement,
  props: SpaceFrameProps,
): CachedSpaceFrame {
  const spaceId = props.app.id;
  // A page this viewer used waits for them whatever revision shows meanwhile: its place asks
  // for it by its own key once it sees it.
  const outdated = new Set(
    records
      .filter(
        (record) =>
          !record.shown &&
          record.spaceId === spaceId &&
          record.key !== key &&
          !(record.used && sameSpaceViewer(record.props.app, props.app)),
      )
      .map((record) => record.id),
  );
  remove(outdated);
  const kept = records.find((record) => !record.shown && !record.stopped && record.key === key);
  if (kept !== undefined && moveKeepingPage(slot, kept.host)) {
    kept.host.removeAttribute("style");
    const shown: FrameRecord = { ...kept, props, shown: true };
    publish(records.map((record) => (record.id === kept.id ? shown : record)));
    return shown;
  }
  if (kept !== undefined) remove(new Set([kept.id]));
  const host = document.createElement("div");
  host.className = "flex min-h-0 flex-1 flex-col";
  slot.appendChild(host);
  frameCount += 1;
  const created: FrameRecord = {
    id: `space-frame-${frameCount}`,
    key,
    spaceId,
    host,
    props,
    shown: true,
    started: false,
    stopped: false,
    gone: false,
    used: false,
    revisionChanged: false,
    hiddenAt: 0,
  };
  publish([...records, created]);
  return created;
}

/** Gives a shown frame its place's latest props. */
export function updateSpaceFrame(id: string, props: SpaceFrameProps): void {
  const current = records.find((record) => record.id === id);
  if (current === undefined || !current.shown) return;
  const names = Object.keys({ ...current.props, ...props }) as (keyof SpaceFrameProps)[];
  if (names.every((name) => Object.is(current.props[name], props[name]))) return;
  publish(records.map((record) => (record.id === id ? { ...record, props } : record)));
}

/**
 * The frame's place is going: keeps the frame off screen at the size it had, so its page does
 * not lay out again when it comes back. A frame whose page has not connected or has stopped,
 * and one whose key another place still shows, is dropped instead: one frame is kept for a
 * key, the last one shown.
 */
export function hideSpaceFrame(id: string): void {
  const current = records.find((record) => record.id === id);
  if (current === undefined || !current.shown) return;
  const duplicate = records.some((record) => record.id !== id && record.key === current.key);
  const { width, height } = current.host.getBoundingClientRect();
  const keepable = current.started && !current.stopped && !current.gone && !duplicate;
  if (!keepable || parking === null || !moveKeepingPage(parking, current.host)) {
    remove(new Set([id]));
    return;
  }
  current.host.style.cssText = `position:absolute;left:0;top:0;width:${width}px;height:${height}px`;
  hideCount += 1;
  const hidden: FrameRecord = {
    ...current,
    shown: false,
    hiddenAt: hideCount,
    // Its place's callbacks are gone with the place. A page that learns its revision changed
    // while kept is out of date, so it goes, unless the viewer used it: that one waits for them.
    props: {
      ...current.props,
      onAddComment: undefined,
      onRevisionChanged: () => {
        const kept = records.find((record) => record.id === id);
        if (kept?.used) kept.revisionChanged = true;
        else stopSpaceFrame(id);
      },
    },
  };
  const next = records.map((record) => (record.id === id ? hidden : record));
  const kept = next
    .filter((record) => !record.shown)
    .sort((left, right) => left.hiddenAt - right.hiddenAt);
  const overflow = new Set(
    kept.slice(0, Math.max(0, kept.length - SPACE_FRAME_CACHE_LIMIT)).map((record) => record.id),
  );
  records = next;
  if (overflow.size > 0) remove(overflow);
  else publish(next);
}

/** Notes that the pages of the frames shown for `key` learned of a newer revision. */
export function markSpaceFramesRevisionChanged(key: string): void {
  for (const record of records) {
    if (record.shown && record.key === key) record.revisionChanged = true;
  }
}

/** Notes that the viewer has used the page of the frames shown for `key`. */
export function markSpaceFramesUsed(key: string): void {
  for (const record of records) if (record.shown && record.key === key) record.used = true;
}

/** The viewer chose to reload: the frames shown for `key` are no longer kept for what they hold. */
export function unmarkSpaceFramesUsed(key: string): void {
  for (const record of records) {
    if (record.shown && record.key === key) {
      record.used = false;
      record.revisionChanged = false;
    }
  }
}

type SpaceViewer = SpaceFrameProps["app"];

/** Whether two reads of a space are for the same viewer with the same access. */
export function sameSpaceViewer(left: SpaceViewer, right: SpaceViewer): boolean {
  const access = ({ permissions }: SpaceViewer) =>
    [permissions.read, permissions.write_data, permissions.publish, permissions.manage].join();
  return left.viewer_id === right.viewer_id && access(left) === access(right);
}

/**
 * The content of a kept frame of `space` whose page this viewer has used, with the access they
 * have now. Its place shows that page again, with what they typed, and asks before a newer
 * revision replaces it. A project's Home has pages of its own: `ticketsProjectId` names the Home
 * asking, and a place outside one leaves it out.
 */
export function usedSpaceFrameContent(
  space: SpaceViewer,
  ticketsProjectId?: string,
): SpaceFrameProps["content"] | undefined {
  return records.find(
    (record) =>
      !record.shown &&
      !record.stopped &&
      record.used &&
      record.spaceId === space.id &&
      record.props.ticketsProject?.id === ticketsProjectId &&
      sameSpaceViewer(record.props.app, space),
  )?.props.content;
}

/** The frame's page connected: from here its place can leave it to be kept. */
export function noteSpaceFrameStarted(id: string): void {
  const current = records.find((record) => record.id === id);
  if (current === undefined) return;
  current.started = true;
  // A page that stopped and was loaded again is a working one.
  current.stopped = false;
}

/** The frame can't be kept (its page stopped, or failed to render): it goes with its place, or now. */
export function stopSpaceFrame(id: string): void {
  const current = records.find((record) => record.id === id);
  if (current === undefined) return;
  if (!current.shown) {
    remove(new Set([id]));
    return;
  }
  current.stopped = true;
}

/**
 * The space is gone: its kept frames go now, and one a place still shows goes with its place
 * rather than being kept.
 */
export function dropSpaceFrames(spaceId: string): void {
  for (const record of records) if (record.spaceId === spaceId) record.gone = true;
  remove(
    new Set(
      records
        .filter((record) => !record.shown && record.spaceId === spaceId)
        .map((record) => record.id),
    ),
  );
}

/** Forgets every frame and the parking element; for tests. */
export function resetSpaceFrameCache(): void {
  for (const record of records) record.host.remove();
  parking = null;
  frameCount = 0;
  hideCount = 0;
  publish([]);
}
