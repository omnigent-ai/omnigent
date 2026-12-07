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
import { beginSpaceOpening, endSpaceOpening, withSpaceFullScreen } from "@/lib/spaceRailTabs";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { SpaceUnavailable } from "./SpaceUnavailable";
import { appPathFromUrl, spaceOpenKeepsSidebar } from "./spaceNavigation";
import { spaceContentQuery, useLinkedSpacesSync, useSpace } from "./spaceQueries";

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
  const error = space.isError ? space.error : openError;
  // A link opened in this tab shows the opening screen until the space is on screen beside its
  // session, instead of the session it moves to (see `opening` in the space rail's store).
  useEffect(() => {
    if (!keepSidebar) beginSpaceOpening(spaceId, data?.name ?? null);
  }, [spaceId, keepSidebar, data?.name]);
  useEffect(() => {
    if (error !== undefined) endSpaceOpening(spaceId);
  }, [error, spaceId]);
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
    openSpaceFullScreen(data, open, { keepSidebar }).catch((failure: unknown) => {
      if (!cancelled) setOpenError(failure);
    });
    return () => {
      cancelled = true;
    };
  }, [data, go, keepSidebar, attempt]);

  if (error === undefined) {
    return (
      <div
        role="status"
        className="flex min-h-0 flex-1 items-center justify-center gap-2 text-ui text-muted-foreground"
      >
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
