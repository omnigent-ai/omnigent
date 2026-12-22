import { useLayoutEffect, useRef } from "react";
import { useLocation, useNavigate, useNavigationType } from "@/lib/routing";
import {
  PROJECT_PANEL_SESSION_PARAM,
  previousPanelSession,
  withPreviousPanelSession,
} from "./projectHomeNavigation";

/**
 * The chat the side panel moved from to *shownSessionId*, which one step back returns to.
 * A push from one shown chat to another notes it on the new history entry, so it lasts
 * through Back and Forward; a replace or a panel opened from none notes nothing.
 */
export function usePreviousPanelSession(shownSessionId: string | null): string | null {
  const location = useLocation();
  const navigationType = useNavigationType();
  const navigate = useNavigate();
  const shown = useRef<{
    key: string;
    sessionId: string | null;
    movedFrom: string | null;
  } | null>(null);
  const before = shown.current;
  // The URL names the next chat before the roster may resolve it.
  const requested = new URLSearchParams(location.search).get(PROJECT_PANEL_SESSION_PARAM);
  // Named from the move itself until the entry's state does, so Back doesn't show late.
  const movedFrom =
    before === null
      ? null
      : before.key === location.key
        ? before.movedFrom
        : navigationType === "PUSH" &&
            before.sessionId !== null &&
            requested !== null &&
            requested !== before.sessionId
          ? before.sessionId
          : null;
  useLayoutEffect(() => {
    const noted = shown.current?.key === location.key;
    shown.current = { key: location.key, sessionId: shownSessionId, movedFrom };
    if (noted || movedFrom === null || previousPanelSession(location.state) === movedFrom) return;
    void navigate(
      { search: location.search, hash: location.hash },
      { replace: true, state: withPreviousPanelSession(location.state, movedFrom) },
    );
  }, [location, movedFrom, navigate, shownSessionId]);
  if (shownSessionId === null) return null;
  return previousPanelSession(location.state) ?? movedFrom;
}
