/**
 * A space's link (`/space/:spaceId`). It replaces itself with the space filling the screen
 * where it opens (`?space=`), keeping the sidebar for an open from inside Omnigent and closing it
 * for a link opened fresh.
 */
import { useCallback, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";

import { PageScroll } from "@/components/PageScroll";
import { Link, useLocation, useNavigate, useParams } from "@/lib/routing";
import { withSpaceFullScreen } from "@/lib/spaceRailTabs";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SpaceUnavailable } from "./SpaceUnavailable";
import { appPathFromUrl, spaceOpenKeepsSidebar } from "./spaceNavigation";
import {
  rememberSpaceSession,
  spaceContentQuery,
  spaceSessionKey,
  useLinkedSpacesSync,
  useSpace,
} from "./spaceQueries";

export function SpaceOpenPage() {
  const { spaceId = "" } = useParams<{ spaceId: string }>();
  const location = useLocation();
  const keepSidebar = spaceOpenKeepsSidebar(location);
  const space = useSpace(spaceId);
  // Showing the space here links it to the session it opens; that session's panel must list it
  // before the page moves there, so the link's answer is kept in the cache.
  useLinkedSpacesSync();
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const go = useCallback(
    (url: string) =>
      navigate(withSpaceFullScreen(appPathFromUrl(url), spaceId), {
        replace: true,
        // The session's URL is a new entry, so its state carries the decision made here.
        state: { keepSidebar },
      }),
    [navigate, spaceId, keepSidebar],
  );
  const [openError, setOpenError] = useState<unknown>(undefined);
  const [attempt, setAttempt] = useState(0);

  const data = space.data;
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
    const open = (url: string) => {
      if (!cancelled) go(url);
    };
    // The session lookup may answer after this page has moved on, so its correction is not guarded.
    const remembered = {
      sessionId: queryClient.getQueryData<string>(spaceSessionKey(data.id)),
      remember: (sessionId: string | null) => rememberSpaceSession(queryClient, data.id, sessionId),
      isOnSession: (sessionId: string) => window.location.pathname.endsWith(`/c/${sessionId}`),
    };
    openSpaceFullScreen(data, open, { keepSidebar, remembered, navigateLater: go }).catch(
      (error: unknown) => {
        if (!cancelled) setOpenError(error);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [data, go, keepSidebar, attempt, queryClient]);

  const error = space.isError ? space.error : openError;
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
        onRetry={() => (space.isError ? void space.refetch() : setAttempt((n) => n + 1))}
      />
    </PageScroll>
  );
}
