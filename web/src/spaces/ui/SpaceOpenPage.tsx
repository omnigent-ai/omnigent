/**
 * A space's link (`/space/:spaceId`). It opens the space in the mode the viewer last chose for it
 * (default full screen), and never changes the sidebar.
 */
import { joinTitle, useDocumentTitle } from "@/lib/documentTitle";
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { Link, useLocation, useNavigate, useParams, useRebasePath } from "@/lib/routing";
import {
  beginSpaceOpening,
  endSpaceOpening,
  SPACE_FULL_SCREEN_PARAM,
  spaceOpensFullScreen,
  withSpaceFullScreen,
} from "@/lib/spaceRailTabs";
import { startSpaceOpen } from "./openSpace";
import { onSpaceOpenStart } from "./useOpenSpaceInPlace";
import { SpaceUnavailable } from "./SpaceUnavailable";
import { appPathFromUrl, onSpaceNavigation, spaceOpenIsInApp } from "./spaceNavigation";
import { useLinkedSpacesSync, useSpace } from "./spaceQueries";

export function SpaceOpenPage() {
  const { spaceId = "" } = useParams<{ spaceId: string }>();
  const location = useLocation();
  const isMobile = useIsMobileViewport();
  const fullScreen = useMemo(
    () => (isMobile ? true : spaceOpensFullScreen(spaceId)),
    // Capture once per navigation so updating the remembered mode during open does not re-trigger it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [isMobile, spaceId, location.key],
  );
  const space = useSpace(spaceId);
  useDocumentTitle(joinTitle(space.data?.name, "Spaces"));
  // Showing the space here links it to the session it opens; that session's panel must list it
  // before the page moves there, so the link's answer is kept in the cache.
  useLinkedSpacesSync();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const rebasePath = useRebasePath();
  const go = useCallback(
    (url: string) => {
      const path = appPathFromUrl(url);
      navigate(fullScreen ? withSpaceFullScreen(path, spaceId) : path, { replace: true });
    },
    [navigate, spaceId, fullScreen],
  );
  const [openError, setOpenError] = useState<unknown>(undefined);
  const [attempt, setAttempt] = useState(0);
  // The sessions the sidebar has loaded, read as the open begins: a session among them exists.
  const loadedRows = useContext(SidebarDataContext)?.loadedRows;
  const loadedRowsRef = useRef(loadedRows);
  // A menu open started while this page is up wins; each navigation here, or Retry, starts over.
  const supersededRef = useRef(false);
  useEffect(() => {
    supersededRef.current = false;
    setOpenError(undefined);
  }, [location.key, spaceId]);
  useEffect(
    () =>
      onSpaceOpenStart(() => {
        supersededRef.current = true;
      }),
    [],
  );
  loadedRowsRef.current = loadedRows;

  const data = space.data;
  const error = space.isError ? space.error : openError;
  const failed = error !== undefined;
  // A link opened in this tab shows the opening screen until the space is on screen beside its
  // session, instead of the session it moves to (see `opening` in the space rail's store). Each
  // attempt begins it again, so Retry is covered too. Read in the effect, after the app root
  // records the committed path in its layout effect.
  useEffect(() => {
    if (!failed && !spaceOpenIsInApp(location)) beginSpaceOpening(spaceId, data?.name ?? null);
  }, [spaceId, location, data?.name, attempt, failed]);
  useEffect(() => {
    if (failed) endSpaceOpening(spaceId);
  }, [failed, spaceId]);
  useEffect(() => {
    if (data === undefined) return undefined;
    let cancelled = false;
    // A space opened from the Spaces menu meanwhile wins: this open then changes nothing more.
    // Watched past this page's unmount too, for the open's remembered-session correction.
    let supersededLater = false;
    let ownedPath: string | null = null;
    let left = false;
    const stopWatchingOpen = onSpaceOpenStart(() => {
      supersededLater = true;
    });
    const stopWatchingNavigation = onSpaceNavigation((pathname, search) => {
      if (ownedPath === null || left) return;
      const shownSpace = new URLSearchParams(search).get(SPACE_FULL_SCREEN_PARAM);
      if (pathname !== ownedPath || (shownSpace !== null && shownSpace !== spaceId)) left = true;
    });
    const stopWatching = () => {
      stopWatchingOpen();
      stopWatchingNavigation();
    };
    const superseded = () => supersededRef.current || supersededLater || left;
    let atKnownSession = false;
    setOpenError(undefined);
    // StrictMode mounts effects twice. Start only after its first cleanup has run, so it cannot
    // send duplicate link requests or create two new-session handoffs.
    queueMicrotask(() => {
      if (cancelled || superseded()) {
        stopWatching();
        return;
      }
      const opening = startSpaceOpen(
        data,
        (url) => {
          if (cancelled || superseded()) return;
          const pathname = new URL(appPathFromUrl(url), window.location.origin).pathname;
          ownedPath = rebasePath(pathname).replace(/\/+$/, "") || "/";
          go(url);
        },
        {
          fullScreen,
          loadedRows: loadedRowsRef.current,
          queryClient,
          wanted: () => !cancelled && !superseded(),
        },
      );
      atKnownSession = opening.atKnownSession;
      void opening.done.finally(stopWatching).catch(() => {});
      void opening.done.catch((failure: unknown) => {
        if (!cancelled && !superseded()) setOpenError(failure);
      });
    });
    return () => {
      // A known session opens immediately; its background correction checks the current page.
      if (!atKnownSession) {
        cancelled = true;
        stopWatching();
      }
    };
    // Each navigation to this page opens the space again, even when its details are cached.
  }, [data, go, fullScreen, attempt, queryClient, location.key, rebasePath, spaceId]);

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
          // The viewer asks for this space again, over any earlier choice.
          supersededRef.current = false;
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
