// The reply dock of a gadget filling the screen over a session: Reply adds the selection to a
// composer over the gadget instead of leaving full screen, editing that session's own draft.
import { create } from "zustand";
import { useGadgetRailRequest } from "@/lib/gadgetRailTabs";

/** The session the gadget fills the screen over, whose draft the dock edits. */
export interface GadgetReplyTarget {
  sessionId: string;
}

interface GadgetReplyDockState {
  gadgetId: string | null;
  target: GadgetReplyTarget | null;
  expanded: boolean;
  /** Quotes waiting for the dock's composer, which adds them once it shows. */
  queued: string[];
}

export const useGadgetReplyDock = create<GadgetReplyDockState>(() => ({
  gadgetId: null,
  target: null,
  expanded: false,
  queued: [],
}));

/** The composer entry the dock edits for `target`, kept one with the session's draft. */
export function gadgetReplyComposerKey(target: GadgetReplyTarget): string {
  return `gadget-dock:${target.sessionId}`;
}

/**
 * Where Reply from the gadget `app` goes while it fills the screen over `railSessionId`, or null
 * when the dock doesn't apply: the gadget isn't full screen there, or the viewer can't write in
 * that session. Beside New session, Reply adds to the message that starts the gadget session.
 */
export function gadgetReplyDockTarget(
  app: { id: string },
  railSessionId: string | undefined,
  canWriteRailSession: boolean,
): GadgetReplyTarget | null {
  if (railSessionId === undefined || !canWriteRailSession) return null;
  return useGadgetRailRequest.getState().fullScreenGadgetId === app.id
    ? { sessionId: railSessionId }
    : null;
}

/** Opens the dock for `gadgetId` with `quote` added to its draft. */
export function addGadgetReplyQuote(
  gadgetId: string,
  target: GadgetReplyTarget,
  quote: string,
): void {
  useGadgetReplyDock.setState((state) => {
    const same = state.gadgetId === gadgetId && state.target?.sessionId === target.sessionId;
    return {
      gadgetId,
      target,
      expanded: true,
      queued: same ? [...state.queued, quote] : [quote],
    };
  });
}

/** Takes the quotes waiting for the dock's composer. */
export function takeGadgetReplyQuotes(): string[] {
  const { queued } = useGadgetReplyDock.getState();
  if (queued.length === 0) return queued;
  useGadgetReplyDock.setState({ queued: [] });
  return queued;
}

export function setGadgetReplyDockExpanded(expanded: boolean): void {
  if (useGadgetReplyDock.getState().expanded !== expanded)
    useGadgetReplyDock.setState({ expanded });
}

/** Closes the dock; its draft stays the session's. */
export function closeGadgetReplyDock(): void {
  useGadgetReplyDock.setState({ gadgetId: null, target: null, expanded: false, queued: [] });
}
