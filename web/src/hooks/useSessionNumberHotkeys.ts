// Cmd/Ctrl+1..9 jumps to the Nth listed session, even from a text field, and Cmd/Ctrl+Alt+Shift+1..9
// to the 10th–18th; Cmd+0 stays Actual Size. A browser adds Alt to the first nine (plain
// Cmd/Ctrl+digit switches tabs). Bind once; registry.ts owns the chords.

import { useEffect, useRef } from "react";
import { isMacPlatform } from "@/lib/hotkeys";
import { useNavigate, useRebasePath } from "@/lib/routing";
import { sessionIdAtPath } from "@/lib/sessionRoutes";
import { matchedSessionNumberSlot, SESSION_NUMBER_SLOT_COUNT } from "@/lib/shortcuts/registry";

/** How many listed sessions have a jump chord; the sidebar numbers that many rows. */
export const SESSION_HOTKEY_SLOT_COUNT = SESSION_NUMBER_SLOT_COUNT;

/**
 * @param orderedSessionIds Conversation ids the sidebar shows, in render order.
 */
export function useSessionNumberHotkeys(
  orderedSessionIds: readonly string[],
  isMac = isMacPlatform(),
): void {
  const navigate = useNavigate();
  const rebasePath = useRebasePath();
  // Bound once; the ref keeps the handler reading the live list and mount.
  const latest = useRef({ orderedSessionIds, rebasePath });
  latest.current = { orderedSessionIds, rebasePath };

  useEffect(() => {
    const handler = (e: globalThis.KeyboardEvent): void => {
      // AltGr+digit composes a character instead, so it never matches.
      const index = matchedSessionNumberSlot(e, { mac: isMac });
      if (index === -1) return;

      const { orderedSessionIds: ids, rebasePath: rebase } = latest.current;
      const targetId = ids[index];
      // No session at that slot: leave the native event untouched.
      if (!targetId) return;

      e.preventDefault(); // suppress the browser's native ⌘-digit tab-switch
      // The URL, not the rendered route: right after leaving a session the router still renders
      // it while the next page loads, and its digit must still go back to it.
      if (sessionIdAtPath(window.location.pathname, rebase) !== targetId) {
        navigate(`/c/${targetId}`);
      }
    };

    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [navigate, isMac]);
}
