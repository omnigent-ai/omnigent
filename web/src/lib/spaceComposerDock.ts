// The session's own composer, shown over a space filling the screen beside that session. Reply in
// the space opens it next to the selection; the session page renders its composer there through
// a portal, so there is still one composer with one draft.
import { useSyncExternalStore } from "react";
import { create } from "zustand";
import { getSessionDraft, subscribeSessionDrafts, useHasSessionDraft } from "./sessionDrafts";

/** A selection's box, in the space frame's own coordinates. */
export interface SpaceSelectionRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface SpaceComposerDockState {
  /** The session whose composer shows over its full screen space, and that space. */
  sessionId: string | null;
  spaceId: string | null;
  open: boolean;
  /** The selection it last opened by; null opens it at the bottom of the space. */
  anchor: SpaceSelectionRect | null;
  /** Where the viewer moved it, in the space's coordinates; null keeps it by the anchor. */
  moved: { left: number; top: number } | null;
  /** Where the session page renders its composer while the dock is open. */
  element: HTMLElement | null;
}

export const useSpaceComposerDock = create<SpaceComposerDockState>(() => ({
  sessionId: null,
  spaceId: null,
  open: false,
  anchor: null,
  moved: null,
  element: null,
}));

/** Opens the session's composer over its full screen space, next to `anchor`. */
export function openSpaceComposerDock(
  sessionId: string,
  spaceId: string,
  anchor: SpaceSelectionRect | null,
): void {
  // A new Reply opens it by its selection again, wherever it was moved before.
  useSpaceComposerDock.setState({ sessionId, spaceId, open: true, anchor, moved: null });
}

/** Opens it again where it last was; the draft is the session's, so nothing else changes. */
export function reopenSpaceComposerDock(sessionId: string, spaceId: string): void {
  const state = useSpaceComposerDock.getState();
  const sameDock = state.sessionId === sessionId && state.spaceId === spaceId;
  useSpaceComposerDock.setState({
    sessionId,
    spaceId,
    open: true,
    anchor: sameDock ? state.anchor : null,
    moved: sameDock ? state.moved : null,
  });
}

/** Moves the open popover to `position`, or back by its selection for null. */
export function moveSpaceComposerDock(position: { left: number; top: number } | null): void {
  useSpaceComposerDock.setState({ moved: position });
}

/** Closes it; the composer goes back to the session page, keeping its draft. */
export function closeSpaceComposerDock(): void {
  if (useSpaceComposerDock.getState().open) useSpaceComposerDock.setState({ open: false });
}

/**
 * `handler` (a send, or a skill sent as a slash command) followed by closing the dock: sending from
 * the popover closes it. The composer stays mounted, so its cleared draft goes back with it.
 */
export function thenCloseSpaceComposerDock<Args extends unknown[], Result>(
  handler: (...args: Args) => Result,
): (...args: Args) => Result {
  return (...args) => {
    const result = handler(...args);
    closeSpaceComposerDock();
    return result;
  };
}

/** Forgets the dock, for example when its space leaves full screen. */
export function resetSpaceComposerDock(): void {
  useSpaceComposerDock.setState({
    sessionId: null,
    spaceId: null,
    open: false,
    anchor: null,
    moved: null,
    element: null,
  });
}

export function setSpaceComposerDockElement(element: HTMLElement | null): void {
  if (useSpaceComposerDock.getState().element !== element)
    useSpaceComposerDock.setState({ element });
}

/** Where `sessionId`'s composer renders now: the open dock's body, or null for its own page. */
export function useSpaceComposerDockTarget(sessionId: string | null): HTMLElement | null {
  return useSpaceComposerDock((state) =>
    sessionId !== null && state.open && state.sessionId === sessionId ? state.element : null,
  );
}

/** How many quote cards `sessionId`'s draft holds, and whether it holds anything. */
export function useSessionDraftSummary(sessionId: string): { quotes: number; any: boolean } {
  const quotes = useSyncExternalStore(
    subscribeSessionDrafts,
    () => getSessionDraft(sessionId)?.replyDraft?.quotes.length ?? 0,
  );
  const any = useHasSessionDraft(sessionId);
  return { quotes, any };
}

/** The badge text for a draft: "Draft", or "Draft · N quotes". */
export function spaceDraftLabel(quotes: number): string {
  if (quotes === 0) return "Draft";
  return `Draft · ${quotes} ${quotes === 1 ? "quote" : "quotes"}`;
}

/** The gap the popover keeps from the space's edges. */
export const SPACE_COMPOSER_MARGIN = 8;
const MARGIN = SPACE_COMPOSER_MARGIN;

/**
 * Where the composer popover goes in the space's `area` (its size, in its own coordinates):
 * below the selection, above it when there's no room below, else at the bottom, kept inside.
 */
export function spaceComposerPosition(
  area: { width: number; height: number },
  anchor: SpaceSelectionRect | null,
  size: { width: number; height: number },
): { left: number; top: number } {
  const clamp = (value: number, min: number, max: number) =>
    min > max ? min : Math.min(Math.max(value, min), max);
  const maxLeft = area.width - size.width - MARGIN;
  const maxTop = area.height - size.height - MARGIN;
  if (anchor === null) {
    return {
      left: clamp((area.width - size.width) / 2, MARGIN, maxLeft),
      top: clamp(maxTop, MARGIN, maxTop),
    };
  }
  const left = clamp(anchor.x + anchor.width / 2 - size.width / 2, MARGIN, maxLeft);
  const below = anchor.y + anchor.height + MARGIN;
  const above = anchor.y - MARGIN - size.height;
  const top =
    below + size.height + MARGIN <= area.height ? below : above >= MARGIN ? above : maxTop;
  return { left, top: clamp(top, MARGIN, maxTop) };
}

/** `position` kept inside the space's `area` with the popover's margin, as far as it fits. */
export function clampSpaceComposerPosition(
  position: { left: number; top: number },
  area: { width: number; height: number },
  size: { width: number; height: number },
): { left: number; top: number } {
  const clamp = (value: number, max: number) =>
    MARGIN > max ? MARGIN : Math.min(Math.max(value, MARGIN), max);
  return {
    left: clamp(position.left, area.width - size.width - MARGIN),
    top: clamp(position.top, area.height - size.height - MARGIN),
  };
}

/** The heights the composer's scrolling regions get, so the whole popover fits. */
export interface SpaceComposerScrollBudget {
  input: number;
  attachments: number;
}

const MIN_INPUT_HEIGHT = 48;
const MIN_EDITOR_HEIGHT = 24;
const MIN_ATTACHMENTS_HEIGHT = 40;
// Attachments get at most this share of the room when both can't fit.
const ATTACHMENTS_SHARE = 0.4;

/** The heights of one of the composer's scrolling regions: as shown, and its content's. */
export interface SpaceComposerRegion {
  shown: number;
  content: number;
}

/**
 * Caps for the composer's input (quotes and text) and attachment regions, so a popover of
 * `frameHeight` fits in `available` with its Send row in view. The rest of the popover keeps its
 * height. The caps follow the regions' content heights, not their capped ones, so applying them
 * changes nothing the next time they're measured.
 */
export function spaceComposerScrollBudget(
  available: number,
  frameHeight: number,
  input: SpaceComposerRegion,
  attachments: SpaceComposerRegion,
): SpaceComposerScrollBudget {
  const room = available - (frameHeight - input.shown - attachments.shown);
  // Everything fits: nothing needs to scroll.
  if (input.content + attachments.content <= room) return { input: room, attachments: room };
  let attachmentsCap = Math.min(
    attachments.content,
    Math.max(MIN_ATTACHMENTS_HEIGHT, Math.round(room * ATTACHMENTS_SHARE)),
  );
  let inputCap = Math.max(MIN_INPUT_HEIGHT, room - attachmentsCap);
  // A short draft leaves the rest of the room to the attachments.
  if (input.content < inputCap) {
    inputCap = input.content;
    attachmentsCap = Math.max(MIN_ATTACHMENTS_HEIGHT, room - input.content);
  }
  return { input: inputCap, attachments: attachmentsCap };
}

/**
 * The cap for the composer's editor in an input region capped at `inputCap`: what the region's
 * padding and quote cards (`chrome`) leave, so a full editor doesn't push the region past its cap.
 */
export function spaceComposerEditorCap(inputCap: number, chrome: number): number {
  return Math.max(MIN_EDITOR_HEIGHT, inputCap - chrome);
}
