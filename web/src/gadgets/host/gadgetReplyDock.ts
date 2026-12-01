// The reply dock of a gadget filling the screen: Reply adds the selection to a composer over the
// gadget instead of leaving full screen. It edits the draft of the session behind the gadget, or,
// with no session yet, a draft that starts the viewer's gadget session.
import { create } from "zustand";
import { useGadgetRailRequest } from "@/lib/gadgetRailTabs";

/** Where the dock's message goes. */
export type GadgetReplyTarget =
  /** The session the gadget fills the screen over, whose own draft the dock edits. */
  | { kind: "session"; sessionId: string }
  /** No session yet: sending starts the viewer's gadget session beside the gadget. */
  | { kind: "start" };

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

/** The composer entry the dock edits for `target`. */
export function gadgetReplyComposerKey(gadgetId: string, target: GadgetReplyTarget): string {
  // A `pending:` entry belongs to no session; its send starts one.
  return target.kind === "session"
    ? `gadget-dock:${target.sessionId}`
    : `pending:gadget-dock:${gadgetId}`;
}

/**
 * Where Reply from the gadget `app` goes while it fills the screen, or null when the dock doesn't
 * apply: the gadget isn't full screen, the viewer can't write in the session behind it, or there
 * is no session and they can't start the gadget's session (they get New session, as before).
 */
export function gadgetReplyDockTarget(
  app: { id: string; permissions: { publish: boolean } },
  railSessionId: string | undefined,
  canEditRailSession: boolean,
): GadgetReplyTarget | null {
  const rail = useGadgetRailRequest.getState();
  if (railSessionId !== undefined) {
    return rail.fullScreenGadgetId === app.id && canEditRailSession
      ? { kind: "session", sessionId: railSessionId }
      : null;
  }
  return rail.newSessionMaximized && app.permissions.publish ? { kind: "start" } : null;
}

function sameTarget(first: GadgetReplyTarget | null, second: GadgetReplyTarget): boolean {
  if (first === null || first.kind !== second.kind) return false;
  return (
    first.kind === "start" || (second.kind === "session" && first.sessionId === second.sessionId)
  );
}

/** Opens the dock for `gadgetId` with `quote` added to its draft. */
export function addGadgetReplyQuote(
  gadgetId: string,
  target: GadgetReplyTarget,
  quote: string,
): void {
  useGadgetReplyDock.setState((state) => {
    const same = state.gadgetId === gadgetId && sameTarget(state.target, target);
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

/** Closes the dock; its draft stays with its session (or its pending entry). */
export function closeGadgetReplyDock(): void {
  useGadgetReplyDock.setState({ gadgetId: null, target: null, expanded: false, queued: [] });
}
