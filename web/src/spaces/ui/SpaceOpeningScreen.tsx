/**
 * The opening screen for a space whose link was opened in this tab. It covers the page until the
 * space's frame connects beside its session, or the open fails, so the session the link moves to
 * never shows first (see `beginSpaceOpening`).
 */
import { useEffect } from "react";
import { Loader2Icon } from "lucide-react";

import { useLocation, useRebasePath } from "@/lib/routing";
import {
  SPACE_FULL_SCREEN_PARAM,
  endSpaceOpening,
  spaceCount,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { spaceBoardPath } from "@/spaces/host/spacePages";

export function SpaceOpeningScreen() {
  const opening = useSpaceRailRequest((state) => state.opening);
  const connected = useSpaceRailRequest(
    (state) =>
      opening !== null && spaceCount(state.frameConnections, opening.spaceId) > opening.connections,
  );
  // The space's frame never came up, or the session can't show it: the screen gives way.
  const failed = useSpaceRailRequest(
    (state) =>
      opening !== null &&
      (spaceCount(state.failedStarts, opening.spaceId) > opening.failures ||
        spaceCount(state.frameTimeouts, opening.spaceId) > opening.timeouts ||
        state.fullScreenUnavailable?.spaceId === opening.spaceId),
  );
  const location = useLocation();
  const rebasePath = useRebasePath();
  const spaceId = opening?.spaceId ?? null;
  // Still on the link's page, or on a page that names the space full screen. Any other page
  // (Back, a link) has left the open behind.
  const onOpenPage =
    spaceId !== null &&
    location.pathname.replace(/\/$/, "") === rebasePath(spaceBoardPath(spaceId));
  const onFullScreenPage =
    spaceId !== null &&
    new URLSearchParams(location.search).get(SPACE_FULL_SCREEN_PARAM) === spaceId;
  const done = connected || failed || (spaceId !== null && !onOpenPage && !onFullScreenPage);
  useEffect(() => {
    if (done) endSpaceOpening(spaceId ?? undefined);
  }, [done, spaceId]);
  if (opening === null || done) return null;
  return (
    <div
      role="status"
      data-testid="space-opening-screen"
      className="fixed inset-0 z-[60] flex items-center justify-center gap-2 bg-background text-ui text-muted-foreground"
    >
      <Loader2Icon className="size-4 animate-spin" />
      {opening.name ? `Opening ${opening.name}…` : "Opening space…"}
    </div>
  );
}
