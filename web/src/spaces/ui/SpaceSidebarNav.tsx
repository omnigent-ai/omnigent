// Space in the sidebar's primary navigation, with the viewer's pinned spaces under it,
// indented like sessions under a project. A pinned row opens its space full screen and keeps the
// sidebar open. While a space fills the screen, its pinned row (or Space, for one that isn't
// pinned) is the current item.
import type { MouseEvent } from "react";
import { PanelsTopLeftIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Link, useLocation, useRebasePath } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "@/shell/sidebarStyles";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import { inAppSpaceOpen } from "./spaceNavigation";
import { useSpaceStartId } from "./SpaceRailTabs";
import { useLinkedSpacesSync, useSpacesEnabled, useSpaceShelf } from "./spaceQueries";

/** The space filling the screen, in a session's side panel or beside New session, or null. */
export function useFullScreenSpaceId(): string | null {
  const inRail = useSpaceRailRequest((state) => state.fullScreenSpaceId);
  const newSessionMaximized = useSpaceRailRequest((state) => state.newSessionMaximized);
  const startId = useSpaceStartId();
  return inRail ?? (newSessionMaximized ? startId : null);
}

export function SpaceSidebarNav({
  active,
  onNavigate,
}: {
  /** Whether a Space page is open. */
  active: boolean;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const enabled = useSpacesEnabled();
  const shelf = useSpaceShelf();
  const { pathname } = useLocation();
  const rebasePath = useRebasePath();
  const fullScreenId = useFullScreenSpaceId();
  useLinkedSpacesSync();
  if (!enabled) return null;
  const pinned = shelf.data?.pinned ?? [];
  const isCurrent = (pinId: string) =>
    rebasePath(spaceBoardPath(pinId)) === pathname || fullScreenId === pinId;
  const spaceCurrent =
    (active || fullScreenId !== null) && pinned.every((pin) => !isCurrent(pin.id));
  return (
    <>
      <PrimaryNavLink
        to="/space"
        label="Spaces"
        icon={PanelsTopLeftIcon}
        active={spaceCurrent}
        onClick={onNavigate}
        componentId="sidebar.spaces"
        testId="spaces-nav"
      />
      {pinned.length > 0 && (
        <ul className="m-0 flex list-none flex-col p-0" aria-label="Pinned spaces">
          {pinned.map((pin) => {
            const current = isCurrent(pin.id);
            return (
              <li key={pin.id}>
                <Button
                  asChild
                  variant="ghost"
                  className={cn(
                    SIDEBAR_ROW,
                    "w-full justify-start border-0 pl-8 font-normal text-muted-foreground mobile-touch-target",
                    SIDEBAR_HOVER_HIGHLIGHT,
                    current &&
                      "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)]",
                  )}
                >
                  <Link
                    to={spaceBoardPath(pin.id)}
                    state={inAppSpaceOpen("sidebar")}
                    onClick={onNavigate}
                    componentId="sidebar.spaces.pinned"
                    aria-current={current ? "page" : undefined}
                    title={pin.name}
                  >
                    <span className="truncate">{pin.name}</span>
                  </Link>
                </Button>
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}
