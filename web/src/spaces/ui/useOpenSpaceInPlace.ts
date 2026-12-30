import { type MouseEvent, useCallback } from "react";

import { useLocation, useNavigate, useRebasePath } from "@/lib/routing";
import type { Space } from "@/spaces/api/spaceApi";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import { IN_APP_SPACE_OPEN } from "./spaceNavigation";

const startListeners = new Set<() => void>();

/** Leaves earlier space opens behind when another navigation starts. */
export function supersedeSpaceOpens(): void {
  for (const listener of startListeners) listener();
}

export function onSpaceOpenStart(listener: () => void): () => void {
  startListeners.add(listener);
  return () => startListeners.delete(listener);
}

/** Whether a click should open in place rather than in a new tab. */
export function isPlainSpaceClick(event: MouseEvent<HTMLElement>): boolean {
  return (
    !event.defaultPrevented &&
    event.button === 0 &&
    !event.metaKey &&
    !event.ctrlKey &&
    !event.shiftKey &&
    !event.altKey
  );
}

/** Moves to the space's loading page before resolving its session. */
export function useOpenSpaceInPlace(): { open: (space: Space | string) => void } {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  const open = useCallback(
    (space: Space | string) => {
      const path = spaceBoardPath(typeof space === "string" ? space : space.id);
      // Some hosts retain the same location key for a repeated navigation.
      if (pathname.replace(/\/+$/, "") === rebasePath(path).replace(/\/+$/, "")) return;
      supersedeSpaceOpens();
      navigate(path, { state: IN_APP_SPACE_OPEN });
    },
    [navigate, pathname, rebasePath],
  );
  return { open };
}
