// Opens a space from the Spaces menu without leaving the page first. The page stays while the
// space's session is looked up, then the session opens with the space loading in its own place:
// the side panel, or the full-screen space area. A link page would cover the whole content area.
import { type MouseEvent, useCallback, useContext, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { useLocation, useNavigate } from "@/lib/routing";
import { spaceOpensFullScreen, withSpaceFullScreen } from "@/lib/spaceRailTabs";
import type { Space } from "@/spaces/api/spaceApi";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import { startSpaceOpen } from "./openSpace";
import { IN_APP_SPACE_OPEN, appPathFromUrl } from "./spaceNavigation";
import { ensureSpace } from "./spaceQueries";

// The latest open, across every row and list: starting one leaves any earlier one behind.
let latestOpen = 0;

/** Whether a click should open in place: a plain primary click, not one for a new tab. */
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

/**
 * The caller keeps `useLinkedSpacesSync` mounted (the sidebar's Spaces entry does), so the
 * session the space opens beside lists it before the page moves there.
 */
export function useOpenSpaceInPlace(): {
  /** Opens a space, given as itself when the caller has it, else by its ID. */
  open: (space: Space | string) => void;
  /** The space being opened, until its session opens or the open gives way. */
  openingId: string | null;
} {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const isMobile = useIsMobileViewport();
  const loadedRows = useContext(SidebarDataContext)?.loadedRows;
  const current = useRef({ locationKey: location.key, loadedRows, isMobile, mounted: true });
  current.current = { ...current.current, locationKey: location.key, loadedRows, isMobile };
  useEffect(() => {
    current.current.mounted = true;
    return () => {
      current.current.mounted = false;
    };
  }, []);
  const [openingId, setOpeningId] = useState<string | null>(null);

  const open = useCallback(
    (spaceOrId: Space | string) => {
      const spaceId = typeof spaceOrId === "string" ? spaceOrId : spaceOrId.id;
      const startedAt = current.current.locationKey;
      const token = ++latestOpen;
      const latest = () => token === latestOpen;
      // A viewer who went elsewhere meanwhile, or chose another space, stays with that.
      const stillHere = () =>
        latest() && current.current.mounted && current.current.locationKey === startedAt;
      const fullScreen = current.current.isMobile || spaceOpensFullScreen(spaceId);
      setOpeningId(spaceId);
      const settle = () => setOpeningId((id) => (id === spaceId ? null : id));
      // Only the first move checks the page: a later one (the server naming another session)
      // replaces the page this one opened, and the open checks for itself that it still stands.
      let moved = false;
      const go = (url: string) => {
        if (moved ? !latest() : !stillHere()) return;
        const path = appPathFromUrl(url);
        navigate(fullScreen ? withSpaceFullScreen(path, spaceId) : path, { replace: moved });
        moved = true;
      };
      // The space's own page shows why it can't open and offers Retry.
      const showFailure = () => {
        if (!moved && stillHere()) navigate(spaceBoardPath(spaceId), { state: IN_APP_SPACE_OPEN });
      };
      (typeof spaceOrId === "string"
        ? ensureSpace(queryClient, spaceOrId)
        : Promise.resolve(spaceOrId)
      )
        .then(
          (space) =>
            startSpaceOpen(space, go, {
              fullScreen,
              loadedRows: current.current.loadedRows,
              queryClient,
            }).done,
        )
        .catch(showFailure)
        .finally(settle);
    },
    [navigate, queryClient],
  );
  return { open, openingId };
}
