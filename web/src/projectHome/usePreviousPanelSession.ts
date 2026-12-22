import { useLayoutEffect, useRef } from "react";
import { useLocation, useNavigationType, useReplaceSearchParams } from "@/lib/routing";
import {
  PROJECT_PANEL_SESSION_PARAM,
  previousPanelSession,
  withPreviousPanelSession,
} from "./projectHomeNavigation";

interface ShownPanel {
  key: string;
  sessionId: string | null;
  movedFrom: string | null;
}

/** The chat a push to this entry moved the panel from, before the entry's state names it. */
function movedFromSession(
  before: ShownPanel | null,
  locationKey: string,
  pushed: boolean,
  requested: string | null,
): string | null {
  if (before === null) return null;
  if (before.key === locationKey) return before.movedFrom;
  if (!pushed || before.sessionId === null || requested === null) return null;
  return requested === before.sessionId ? null : before.sessionId;
}

/**
 * The chat the side panel moved from to *shownSessionId*, which one step back returns to.
 * A push from one shown chat to another notes it on the new history entry, so it lasts
 * through Back and Forward; a replace or a panel opened from none notes nothing.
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
  const movedFrom = movedFromSession(
    shown.current,
    location.key,
    navigationType === "PUSH",
    requested,
  );
  useLayoutEffect(() => {
    const noted = shown.current?.key === location.key;
    shown.current = { key: location.key, sessionId: shownSessionId, movedFrom };
    if (noted || movedFrom === null || previousPanelSession(location.state) === movedFrom) return;
    void replaceSearchParams(location.search, withPreviousPanelSession(location.state, movedFrom));
  }, [location, movedFrom, replaceSearchParams, shownSessionId]);
  if (shownSessionId === null) return null;
  const previous = previousPanelSession(location.state) ?? movedFrom;
  // A state that kept its note while the chat changed must not offer Back to the open chat.
  return previous === shownSessionId ? null : previous;
}
