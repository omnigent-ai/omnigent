/**
 * A space's link (`/space/:spaceId`). Opening it fresh in a new tab fills the screen and collapses
 * the sidebar; opening it from inside Omnigent restores its last full-screen mode (default full
 * screen) and leaves the sidebar as it is.
 */
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { Link, useLocation, useNavigate, useParams } from "@/lib/routing";
import {
  beginSpaceOpening,
  endSpaceOpening,
  rememberSpaceFullScreen,
  spaceOpensFullScreen,
  withSpaceFullScreen,
} from "@/lib/spaceRailTabs";
import type { Space } from "@/spaces/api/spaceApi";
import {
  knownSpaceSession,
  openSpaceAtKnownSession,
  openSpaceFullScreen,
} from "@/spaces/host/spaceSession";
import { SpaceUnavailable } from "./SpaceUnavailable";
import { appPathFromUrl, spaceOpenKeepsSidebar } from "./spaceNavigation";
import { sessionSpacesKey, spaceContentQuery, useLinkedSpacesSync, useSpace } from "./spaceQueries";

export function SpaceOpenPage() {
  const { spaceId = "" } = useParams<{ spaceId: string }>();
  const location = useLocation();
  const keepSidebar = spaceOpenKeepsSidebar(location);
  const isMobile = useIsMobileViewport();
  const fullScreen = useMemo(
    () => (!keepSidebar || isMobile ? true : spaceOpensFullScreen(spaceId)),
    // Capture once per navigation so updating the remembered mode during open does not re-trigger it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [keepSidebar, isMobile, spaceId, location.key],
  );
  const space = useSpace(spaceId);
  // Showing the space here links it to the session it opens; that session's panel must list it
  // before the page moves there, so the link's answer is kept in the cache.
  useLinkedSpacesSync();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const go = useCallback(
    (url: string) => {
      const path = appPathFromUrl(url);
      navigate(fullScreen ? withSpaceFullScreen(path, spaceId) : path, {
        replace: true,
        // The session's URL is a new entry, so its state carries the decision made here.
        state: { keepSidebar },
      });
    },
    [navigate, spaceId, keepSidebar, fullScreen],
  );
  const [openError, setOpenError] = useState<unknown>(undefined);
  const [attempt, setAttempt] = useState(0);
  // The sessions the sidebar has loaded, read as the open begins: a session among them exists.
  const loadedRows = useContext(SidebarDataContext)?.loadedRows;
  const loadedRowsRef = useRef(loadedRows);
  loadedRowsRef.current = loadedRows;

  const data = space.data;
  const error = space.isError ? space.error : openError;
  const failed = error !== undefined;
  // A link opened in this tab shows the opening screen until the space is on screen beside its
  // session, instead of the session it moves to (see `opening` in the space rail's store). Each
  // attempt begins it again, so Retry is covered too.
  useEffect(() => {
    if (!keepSidebar && !failed) beginSpaceOpening(spaceId, data?.name ?? null);
  }, [spaceId, keepSidebar, data?.name, attempt, failed]);
  useEffect(() => {
    if (failed) endSpaceOpening(spaceId);
  }, [failed, spaceId]);
  // The content loads while the viewer's session is looked up, so its frame finds it there.
  useEffect(() => {
    if (data?.published_revision) {
      void queryClient.prefetchQuery(spaceContentQuery(data, data.published_revision));
    }
  }, [data, queryClient]);
  useEffect(() => {
    if (data === undefined) return undefined;
    let cancelled = false;
    setOpenError(undefined);
    if (!keepSidebar && !isMobile) rememberSpaceFullScreen(spaceId, true);
    const open = (url: string) => {
      if (!cancelled) go(url);
    };
    // The session this tab last opened the space beside: when it still exists and still shows
    // the space, the page goes there at once, and the server is asked afterwards.
    const known = data.permissions.publish ? knownSpaceSession(spaceId) : null;
    const shownThere =
      known !== null &&
      (loadedRowsRef.current ?? []).some((row) => row.id === known) &&
      (queryClient.getQueryData<Space[]>(sessionSpacesKey(known)) ?? []).some(
        (shown) => shown.id === spaceId,
      );
    if (known !== null && shownThere) {
      // No cleanup: this page unmounts once the session opens, and that must not cancel the call.
      // The call itself checks whether the viewer has moved on before it opens the current session.
      void openSpaceAtKnownSession(data, known, open, { keepSidebar, fullScreen });
      return undefined;
    }
    openSpaceFullScreen(data, open, { keepSidebar, fullScreen }).catch((failure: unknown) => {
      if (!cancelled) setOpenError(failure);
    });
    return () => {
      cancelled = true;
    };
  }, [data, go, keepSidebar, isMobile, fullScreen, spaceId, attempt, queryClient]);

  if (error === undefined) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center gap-2 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" />
        Opening space…
      </div>
    );
  }
  return (
    <PageScroll maxWidthClassName="max-w-4xl" contentClassName="px-4 md:px-8">
      <nav aria-label="Breadcrumb" className="mb-4 text-ui text-muted-foreground">
        <Link to="/space" className="hover:text-foreground">
          Space
        </Link>
      </nav>
      <SpaceUnavailable
        spaceId={spaceId}
        error={error}
        onRetry={() => {
          if (space.isError) void space.refetch();
          else {
            // Cleared here, so the opening screen begins before the attempt opens the space.
            setOpenError(undefined);
            setAttempt((n) => n + 1);
          }
        }}
      />
    </PageScroll>
  );
}
