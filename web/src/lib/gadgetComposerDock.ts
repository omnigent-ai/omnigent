// The session's own composer, shown over a gadget filling the screen beside that session. Reply in
// the gadget opens it next to the selection; the session page renders its composer there through
// a portal, so there is still one composer with one draft.
import { useSyncExternalStore } from "react";
import { create } from "zustand";
import { getSessionDraft, subscribeSessionDrafts } from "./sessionDrafts";

/** A selection's box, in the gadget frame's own coordinates. */
export interface GadgetSelectionRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

interface GadgetComposerDockState {
  /** The session whose composer shows over its full screen gadget, and that gadget. */
  sessionId: string | null;
  gadgetId: string | null;
  open: boolean;
  /** The selection it last opened by; null opens it at the bottom of the gadget. */
  anchor: GadgetSelectionRect | null;
  /** Where the session page renders its composer while the dock is open. */
  element: HTMLElement | null;
}

export const useGadgetComposerDock = create<GadgetComposerDockState>(() => ({
  sessionId: null,
  gadgetId: null,
  open: false,
  anchor: null,
  element: null,
}));

/** Opens the session's composer over its full screen gadget, next to `anchor`. */
export function openGadgetComposerDock(
  sessionId: string,
  gadgetId: string,
  anchor: GadgetSelectionRect | null,
): void {
  useGadgetComposerDock.setState({ sessionId, gadgetId, open: true, anchor });
}

/** Opens it again where it last was; the draft is the session's, so nothing else changes. */
export function reopenGadgetComposerDock(sessionId: string, gadgetId: string): void {
  const state = useGadgetComposerDock.getState();
  const sameDock = state.sessionId === sessionId && state.gadgetId === gadgetId;
  useGadgetComposerDock.setState({
    sessionId,
    gadgetId,
    open: true,
    anchor: sameDock ? state.anchor : null,
  });
}

/** Closes it; the composer goes back to the session page, keeping its draft. */
export function closeGadgetComposerDock(): void {
  if (useGadgetComposerDock.getState().open) useGadgetComposerDock.setState({ open: false });
}

/**
 * `handler` (a send, or a skill sent as a slash command) followed by closing the dock: sending from
 * the popover closes it. The composer stays mounted, so its cleared draft goes back with it.
 */
export function thenCloseGadgetComposerDock<Args extends unknown[]>(
  handler: (...args: Args) => void,
): (...args: Args) => void {
  return (...args) => {
    handler(...args);
    closeGadgetComposerDock();
  };
}

/** Forgets the dock, for example when its gadget leaves full screen. */
export function resetGadgetComposerDock(): void {
  useGadgetComposerDock.setState({
    sessionId: null,
    gadgetId: null,
    open: false,
    anchor: null,
    element: null,
  });
}

export function setGadgetComposerDockElement(element: HTMLElement | null): void {
  if (useGadgetComposerDock.getState().element !== element)
    useGadgetComposerDock.setState({ element });
}

/** Where `sessionId`'s composer renders now: the open dock's body, or null for its own page. */
export function useGadgetComposerDockTarget(sessionId: string | null): HTMLElement | null {
  return useGadgetComposerDock((state) =>
    sessionId !== null && state.open && state.sessionId === sessionId ? state.element : null,
  );
}

/** How many quote cards `sessionId`'s draft holds, and whether it holds anything. */
export function useSessionDraftSummary(sessionId: string): { quotes: number; any: boolean } {
  const quotes = useSyncExternalStore(
    subscribeSessionDrafts,
    () => getSessionDraft(sessionId)?.replyDraft?.quotes.length ?? 0,
  );
  const any = useSyncExternalStore(subscribeSessionDrafts, () => {
    const draft = getSessionDraft(sessionId);
    return Boolean(draft && (draft.text.trim() !== "" || draft.files.length > 0));
  });
  return { quotes, any };
}

/** The badge text for a draft: "Draft", or "Draft · N quotes". */
export function gadgetDraftLabel(quotes: number): string {
  if (quotes === 0) return "Draft";
  return `Draft · ${quotes} ${quotes === 1 ? "quote" : "quotes"}`;
}

const MARGIN = 8;

/**
 * Where the composer popover goes in the gadget's `area` (its size, in its own coordinates):
 * below the selection, above it when there's no room below, else at the bottom, kept inside.
 */
export function gadgetComposerPosition(
  area: { width: number; height: number },
  anchor: GadgetSelectionRect | null,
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
