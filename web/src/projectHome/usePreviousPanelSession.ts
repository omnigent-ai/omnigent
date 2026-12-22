import { useLayoutEffect, useRef } from "react";
import { useLocation, useNavigationType, useReplaceSearchParams } from "@/lib/routing";
import {
  PROJECT_PANEL_SESSION_PARAM,
  previousPanelSession,
  withPreviousPanelSession,
} from "./projectHomeNavigation";

interface ShownPanel {
  key: string;
  /** The chat the entry's URL asks for. */
  requested: string | null;
  sessionId: string | null;
  /** The chat Back from the entry returns to. */
  previous: string | null;
}

/** The chat Back from this entry returns to, from how it was reached, before its state names it. */
function movedFromSession(
  before: ShownPanel | null,
  locationKey: string,
  navigationType: string,
  requested: string | null,
): string | null {
  if (before === null) return null;
  if (before.key === locationKey) return before.previous;
  // A replace keeps the entry's place in history, so a replace that keeps the chat keeps its Back.
  if (navigationType === "REPLACE") return requested === before.requested ? before.previous : null;
  if (navigationType !== "PUSH" || before.sessionId === null || requested === null) return null;
  return requested === before.sessionId ? null : before.sessionId;
}

/**
 * The chat the side panel moved from to *shownSessionId*, which one step back returns to.
 * A push from one shown chat to another notes it on the new history entry, so it lasts
 * through Back and Forward, and a replace that keeps the chat keeps it. A panel opened from
 * none notes nothing.
 */
export function usePreviousPanelSession(shownSessionId: string | null): string | null {
  const location = useLocation();
  const navigationType = useNavigationType();
  // Noting the move must not reach a host's navigation, which may reload the app.
  const replaceSearchParams = useReplaceSearchParams();
  const shown = useRef<ShownPanel | null>(null);
  // The URL names the next chat before the roster may resolve it.
  const requested = new URLSearchParams(location.search).get(PROJECT_PANEL_SESSION_PARAM);
  // Named from the move itself until the entry's state does, so Back doesn't show late.
  const movedFrom = movedFromSession(shown.current, location.key, navigationType, requested);
  const previous = previousPanelSession(location.state) ?? movedFrom;
  useLayoutEffect(() => {
    const noted = shown.current?.key === location.key;
    shown.current = { key: location.key, requested, sessionId: shownSessionId, previous };
    if (noted || movedFrom === null || previousPanelSession(location.state) === movedFrom) return;
    // Notes the move, or restores a note that another replace in the same commit dropped.
    void replaceSearchParams(location.search, withPreviousPanelSession(location.state, movedFrom));
  }, [location, movedFrom, previous, replaceSearchParams, requested, shownSessionId]);
  if (shownSessionId === null) return null;
  // A state that kept its note while the chat changed must not offer Back to the open chat.
  return previous === shownSessionId ? null : previous;
}
