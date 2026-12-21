// Opens a space from the Spaces menu without leaving the page first. The page stays while the
// space's session is looked up, then the session opens with the space loading in its own place:
// the side panel, or the full-screen space area. A link page would cover the whole content area.
import {
  type MouseEvent,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useSyncExternalStore,
} from "react";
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

// The latest open, across every row and list: starting one, or another action that moves the
// page, leaves any earlier one behind. Its space shows a spinner until it opens or gives way.
let latestOpen = 0;
let openingSpace: { token: number; spaceId: string } | null = null;
const openingListeners = new Set<() => void>();
const startListeners = new Set<() => void>();

function setOpeningSpace(next: { token: number; spaceId: string } | null): void {
  openingSpace = next;
  for (const listener of openingListeners) listener();
}

function subscribeOpening(listener: () => void): () => void {
  openingListeners.add(listener);
  return () => openingListeners.delete(listener);
}

const openingSpaceId = () => openingSpace?.spaceId ?? null;

// Every move of the page, heard by each pending open. Any mounted opener reports it (the
// sidebar's always is), so an open whose row has gone, after its own move, still hears it.
let pageKey: string | null = null;
const pageMoveListeners = new Set<(key: string) => void>();

function notePageMove(key: string): void {
  if (key === pageKey) return;
  pageKey = key;
  for (const listener of pageMoveListeners) listener(key);
}

/** Leaves any open still under way behind, for another action that moves the page. */
export function supersedeSpaceOpens(): void {
  latestOpen += 1;
  setOpeningSpace(null);
}

/** Calls `listener` when an open starts, so another pending action can give way to it. */
export function onSpaceOpenStart(listener: () => void): () => void {
  startListeners.add(listener);
  return () => startListeners.delete(listener);
}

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
  useEffect(() => notePageMove(location.key), [location.key]);
  const openingId = useSyncExternalStore(subscribeOpening, openingSpaceId, openingSpaceId);

  const open = useCallback(
    (spaceOrId: Space | string) => {
      const spaceId = typeof spaceOrId === "string" ? spaceOrId : spaceOrId.id;
      const token = ++latestOpen;
      for (const listener of startListeners) listener();
      // On a phone a space always fills the screen, so its own page's opening screen is where
      // it renders; the menu closes as the open starts, and a row's spinner would go unseen.
      if (current.current.isMobile) {
        setOpeningSpace(null);
        navigate(spaceBoardPath(spaceId), { state: IN_APP_SPACE_OPEN });
        return;
      }
      const startedAt = current.current.locationKey;
      // The open owns the page it started on, then each page it moves to itself. Any other move
      // ends it for good, even if Back returns to a page it owned before its answer comes.
      let ownedKey = startedAt;
      let movingItself = false;
      let left = false;
      const onPageMove = (key: string) => {
        if (movingItself) {
          movingItself = false;
          ownedKey = key;
        } else if (key !== ownedKey) {
          left = true;
          // The open is over for this viewer: its row stops showing the wait at once.
          if (openingSpace?.token === token) setOpeningSpace(null);
        }
      };
      pageMoveListeners.add(onPageMove);
      const latest = () => token === latestOpen;
      // A viewer who went elsewhere meanwhile, or chose another space, stays with that.
      const stillHere = () =>
        latest() && !left && current.current.mounted && current.current.locationKey === startedAt;
      const fullScreen = current.current.isMobile || spaceOpensFullScreen(spaceId);
      setOpeningSpace({ token, spaceId });
      const settle = () => {
        pageMoveListeners.delete(onPageMove);
        if (openingSpace?.token === token) setOpeningSpace(null);
      };
      // After its first move the open needs only to be the latest and not left: a later move
      // (the server naming another session) replaces the page this one opened, from any row.
      let moved = false;
      const wanted = () => (moved ? latest() && !left : stillHere());
      const go = (url: string) => {
        if (!wanted()) return;
        const path = appPathFromUrl(url);
        movingItself = true;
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
        .then((space) => {
          // The open also picks the space's tab beside the session, so a superseded one
          // must not start.
          if (!stillHere()) return undefined;
          return startSpaceOpen(space, go, {
            fullScreen,
            loadedRows: current.current.loadedRows,
            queryClient,
            wanted,
          }).done;
        })
        .catch(showFailure)
        .finally(settle);
    },
    [navigate, queryClient],
  );
  return { open, openingId };
}
