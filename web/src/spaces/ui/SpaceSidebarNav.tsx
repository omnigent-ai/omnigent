// Space in the sidebar's primary navigation, with the viewer's pinned spaces under it,
// indented like sessions under a project. A pinned row opens its space full screen and keeps the
// sidebar open. While a space fills the screen, its pinned row (or Space, for one that isn't
// pinned) is the current item. A pinned row ends with its space session's state, as that
// session's own row does.
import { type MouseEvent, useContext } from "react";
import { PanelsTopLeftIcon } from "lucide-react";

import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Button } from "@/components/ui/button";
import type { Conversation } from "@/hooks/useConversations";
import { useSessionIndicatorState } from "@/hooks/useSessionIndicatorState";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { Link, useLocation, useRebasePath } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  SPACE_FULL_SCREEN_PARAM,
  spaceCoversConversation,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "@/shell/sidebarStyles";
import type { PinnedSpace } from "@/spaces/api/spaceApi";
import { sessionIdFromPath, spaceBoardPath } from "@/spaces/host/spacePages";
import { IN_APP_SPACE_OPEN } from "./spaceNavigation";
import { useSpaceStartId } from "./SpaceRailTabs";
import {
  useLinkedSpacesSync,
  useSpaceSessionId,
  useSpacesEnabled,
  useSpaceShelf,
} from "./spaceQueries";

/** The space filling the screen, in a session's side panel or beside New session, or null. */
export function useFullScreenSpaceId(): string | null {
  const inRail = useSpaceRailRequest((state) => state.fullScreenSpaceId);
  const newSessionMaximized = useSpaceRailRequest((state) => state.newSessionMaximized);
  const startId = useSpaceStartId();
  return inRail ?? (newSessionMaximized ? startId : null);
}

/**
 * The state of a pinned space's session, at the end of its row where a session's row has its
 * own: working, waiting for an answer, failed, or with messages the viewer hasn't seen.
 */
function PinnedSpaceSessionState({
  conversation,
  sessionShowing,
}: {
  conversation: Conversation;
  /** Whether the session's chat is on screen now, where its new messages are being read. */
  sessionShowing: boolean;
}) {
  const { sessionState } = useSessionIndicatorState(conversation, sessionShowing);
  if (sessionState === null) return null;
  return (
    <span
      data-testid="pinned-space-session-state"
      // The wide "Needs response" tag keeps its width; the small markers share a centered box,
      // so they line up with the session rows' markers below.
      data-marker={sessionState.kind === "awaiting" ? "tag" : "dot"}
      className={cn(
        // 10px in from a session row's own inset, which the list below adds around its rows.
        "-translate-y-1/2 pointer-events-none absolute top-1/2 right-3.5 flex h-5 items-center",
        sessionState.kind !== "awaiting" && "w-6 justify-center",
      )}
    >
      <SessionStateBadge state={sessionState} inSidebar />
    </span>
  );
}

function PinnedSpaceRow({
  pin,
  current,
  openSessionId,
  onNavigate,
}: {
  pin: PinnedSpace;
  current: boolean;
  /** The session whose chat is on screen, if any: not one a full screen space covers. */
  openSessionId: string | null;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  const sessionId = useSpaceSessionId(pin.id);
  // The sidebar's own rows: a session it hasn't loaded shows no state here either.
  const rows = useContext(SidebarDataContext)?.loadedRows;
  const conversation = sessionId === null ? undefined : rows?.find((row) => row.id === sessionId);
  return (
    <li className="group/pin relative">
      <Button
        asChild
        variant="ghost"
        className={cn(
          SIDEBAR_ROW,
          "w-full justify-start border-0 pl-8 font-normal text-muted-foreground mobile-touch-target",
          // Room for the session's state after the name, as a session's row leaves.
          "group-has-[[data-marker=dot]]/pin:pr-10.5 group-has-[[data-marker=tag]]/pin:pr-31.5",
          SIDEBAR_HOVER_HIGHLIGHT,
          current &&
            "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)]",
        )}
      >
        <Link
          to={spaceBoardPath(pin.id)}
          state={IN_APP_SPACE_OPEN}
          onClick={onNavigate}
          componentId="sidebar.spaces.pinned"
          aria-current={current ? "page" : undefined}
          title={pin.name}
        >
          <span className="truncate">{pin.name}</span>
        </Link>
      </Button>
      {conversation && (
        <PinnedSpaceSessionState
          conversation={conversation}
          sessionShowing={openSessionId === conversation.id}
        />
      )}
    </li>
  );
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
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  const fullScreenId = useFullScreenSpaceId();
  useLinkedSpacesSync();
  // The session whose chat is on screen: not one a space covers, where new messages go unseen.
  const routeSessionId = sessionIdFromPath(pathname, rebasePath("/c/"));
  const urlSpace = new URLSearchParams(search).get(SPACE_FULL_SCREEN_PARAM);
  const chatCovered = useSpaceRailRequest((state) =>
    spaceCoversConversation(state, routeSessionId ?? undefined, urlSpace),
  );
  const openSessionId = chatCovered ? null : routeSessionId;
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
          {pinned.map((pin) => (
            <PinnedSpaceRow
              key={pin.id}
              pin={pin}
              current={isCurrent(pin.id)}
              openSessionId={openSessionId}
              onNavigate={onNavigate}
            />
          ))}
        </ul>
      )}
    </>
  );
}
