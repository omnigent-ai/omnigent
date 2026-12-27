// Space in the sidebar's primary navigation, with the viewer's pinned spaces under it,
// indented like sessions under a project. A pinned row opens its space full screen and keeps the
// sidebar open. While a space fills the screen, its pinned row (or Space, for one that isn't
// pinned) is the current item. A pinned row ends with its space session's state, as that
// session's own row does. Like a project folder, Space's chevron folds the pins away (the open one
// stays), and the list shows a page of pins behind "Show more". Many pins scroll inside a capped
// list, so the sessions below keep their room.
import {
  type MouseEvent,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Loader2Icon, PanelsTopLeftIcon } from "lucide-react";

import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Button } from "@/components/ui/button";
import type { Conversation } from "@/hooks/useConversations";
import { useSessionIndicatorState } from "@/hooks/useSessionIndicatorState";
import type { SessionState } from "@/hooks/useSessionState";
import { useSidebarDisplayPagination } from "@/hooks/useSidebarDisplayPagination";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { Link, useLocation, useRebasePath } from "@/lib/routing";
import { createStoredPreference } from "@/lib/storedChoicePreference";
import { cn } from "@/lib/utils";
import {
  SPACE_FULL_SCREEN_PARAM,
  spaceCoversConversation,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { hiddenRowsMarkerState } from "@/shell/hiddenRowsMarker";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import { SIDEBAR_HOVER_HIGHLIGHT, SIDEBAR_ROW } from "@/shell/sidebarStyles";
import type { PinnedSpace } from "@/spaces/api/spaceApi";
import { sessionIdFromPath, spaceBoardPath } from "@/spaces/host/spacePages";
import { IN_APP_SPACE_OPEN } from "./spaceNavigation";
import { isPlainSpaceClick, useOpenSpaceInPlace } from "./useOpenSpaceInPlace";
import { useSpaceStartId } from "./SpaceRailTabs";
import {
  useLinkedSpacesSync,
  useSpaceSessionId,
  useSpaceSessionIds,
  useSpacesEnabled,
  useSpaceShelf,
} from "./spaceQueries";

// How many pins the list shows at first and adds with each Show more, as a project folder does.
const PINNED_SPACES_PAGE_SIZE = 5;

/** The Spaces row's route and icon, shared with the sidebar's More menu and Edit sidebar. */
export const SPACES_PATH = "/space";
export const SPACES_ICON = PanelsTopLeftIcon;

export const PINNED_SPACES_COLLAPSED_STORAGE_KEY = "omnigent:sidebar-pinned-spaces-collapsed";

// Per device, like the sidebar's other folded sections.
const collapsedPreference = createStoredPreference<boolean>(
  PINNED_SPACES_COLLAPSED_STORAGE_KEY,
  (stored) => (stored === "true" || stored === "false" ? stored === "true" : undefined),
  false,
);

/**
 * The most height the pinned list takes before it scrolls. On the mobile layout, where a row is
 * 40px tall, that is four and a half rows, or three and a half on a short screen: the cut row
 * shows the list goes on. Wider layouts, with 28px rows, take up to 30% of the window.
 */
const PINNED_LIST_MAX_HEIGHT =
  "max-h-[30dvh] max-md:max-h-[180px] max-md:[@media(max-height:740px)]:max-h-[140px]";

/**
 * The session list's scrollbar: the same reserved gutter, so pinned rows end where session rows
 * do, and a thin thumb, here shown while the pointer is over the list.
 */
const PINNED_LIST_SCROLLBAR =
  "[scrollbar-gutter:stable] [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-track]:bg-transparent [scrollbar-color:transparent_transparent] hover:[scrollbar-color:var(--muted-foreground)_transparent] [&::-webkit-scrollbar-thumb]:bg-transparent hover:[&::-webkit-scrollbar-thumb]:bg-muted-foreground";

/** Scrolls the list just enough to show its current row, when it has one out of view. */
function useCurrentRowInView(currentId: string | null) {
  const listRef = useRef<HTMLUListElement>(null);
  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list || currentId === null) return;
    const row = [...list.children].find(
      (child): child is HTMLElement =>
        child instanceof HTMLElement && child.dataset.pinId === currentId,
    );
    if (!row) return;
    // The list is positioned, so a row's offset is from the list's own top.
    const top = row.offsetTop;
    const bottom = top + row.offsetHeight;
    if (top < list.scrollTop) list.scrollTop = top;
    else if (bottom > list.scrollTop + list.clientHeight) {
      list.scrollTop = bottom - list.clientHeight;
    }
  }, [currentId]);
  return listRef;
}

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
  return <PinStateMarker state={sessionState} testId="pinned-space-session-state" />;
}

/** A session state at the end of a row in the pinned list, where a session's row has its own. */
function PinStateMarker({ state, testId }: { state: SessionState | null; testId: string }) {
  if (state === null) return null;
  return (
    <span
      data-testid={testId}
      // The wide "Needs response" tag keeps its width; the small markers share a centered box,
      // so they line up with the session rows' markers below.
      data-marker={state.kind === "awaiting" ? "tag" : "dot"}
      className={cn(
        // At a session row's marker edge: the list keeps the session list's scrollbar gutter,
        // so its rows end where theirs do whether scrollbars take room or overlay.
        "-translate-y-1/2 pointer-events-none absolute top-1/2 right-1 flex h-5 items-center",
        state.kind !== "awaiting" && "w-6 justify-center",
      )}
    >
      <SessionStateBadge state={state} inSidebar />
    </span>
  );
}

function PinnedSpaceRow({
  pin,
  current,
  openSessionId,
  onNavigate,
  onOpen,
  opening,
}: {
  pin: PinnedSpace;
  current: boolean;
  /** The session whose chat is on screen, if any: not one a full screen space covers. */
  openSessionId: string | null;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  onOpen: (spaceId: string) => void;
  /** Whether its space is being opened: its session is being looked up. */
  opening: boolean;
}) {
  const sessionId = useSpaceSessionId(pin.id);
  // The sidebar's own rows: a session it hasn't loaded shows no state here either.
  const rows = useContext(SidebarDataContext)?.loadedRows;
  const conversation = sessionId === null ? undefined : rows?.find((row) => row.id === sessionId);
  return (
    <li className="group/pin relative" data-pin-id={pin.id}>
      <Button
        asChild
        variant="ghost"
        className={cn(
          SIDEBAR_ROW,
          "w-full justify-start border-0 pl-8 font-normal text-muted-foreground mobile-touch-target",
          // Inside the row: the scrolling list would clip a ring drawn around it.
          "focus-visible:ring-inset",
          // Room for the session's state after the name, as a session's row leaves.
          "group-has-[[data-marker=dot]]/pin:pr-8 group-has-[[data-marker=tag]]/pin:pr-29",
          SIDEBAR_HOVER_HIGHLIGHT,
          current &&
            "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)]",
        )}
      >
        <Link
          to={spaceBoardPath(pin.id)}
          state={IN_APP_SPACE_OPEN}
          onClick={(event) => {
            onNavigate?.(event);
            // A click for a new tab keeps the link's own behavior.
            if (!isPlainSpaceClick(event)) return;
            event.preventDefault();
            onOpen(pin.id);
          }}
          componentId="sidebar.spaces.pinned"
          aria-current={current ? "page" : undefined}
          aria-busy={opening || undefined}
          title={pin.name}
        >
          <span className="truncate">{pin.name}</span>
        </Link>
      </Button>
      {opening ? (
        <OpeningMarker />
      ) : (
        conversation && (
          <PinnedSpaceSessionState
            conversation={conversation}
            sessionShowing={openSessionId === conversation.id}
          />
        )
      )}
    </li>
  );
}

/** Where a pinned row's state shows, a spinner while its space's session is looked up. */
function OpeningMarker() {
  return (
    <span
      data-testid="pinned-space-opening"
      data-marker="dot"
      className="-translate-y-1/2 pointer-events-none absolute top-1/2 right-1 flex h-5 w-6 items-center justify-center text-muted-foreground"
    >
      <Loader2Icon aria-hidden className="size-3.5 animate-spin" />
    </span>
  );
}

/** Reports the state a session's own pinned row would show, and renders nothing. */
function HiddenSessionState({
  conversation,
  sessionShowing,
  onState,
}: {
  conversation: Conversation;
  sessionShowing: boolean;
  onState: (sessionId: string, state: SessionState | null) => void;
}) {
  const { sessionState } = useSessionIndicatorState(conversation, sessionShowing);
  const key = JSON.stringify(sessionState);
  useLayoutEffect(() => {
    onState(conversation.id, JSON.parse(key) as SessionState | null);
  }, [conversation.id, key, onState]);
  useLayoutEffect(() => () => onState(conversation.id, null), [conversation.id, onState]);
  return null;
}

/**
 * The state the given pins' sessions show together, on a row that stands in for them. Each
 * session's state is the one its own pinned row would show, from the same hook.
 */
function HiddenPinsMarker({
  pins,
  openSessionId,
}: {
  pins: readonly PinnedSpace[];
  openSessionId: string | null;
}) {
  const sessionIds = useSpaceSessionIds(pins.map((pin) => pin.id));
  const rows = useContext(SidebarDataContext)?.loadedRows;
  // Spaces can share a session: count it once, or its approvals would add up per pin.
  const sessionKey = [...new Set(sessionIds.filter((id) => id !== null))].join(",");
  const conversations = useMemo(() => {
    const byId = new Map((rows ?? []).map((row) => [row.id, row]));
    return sessionKey.split(",").flatMap((id) => {
      const row = byId.get(id);
      return row ? [row] : [];
    });
  }, [rows, sessionKey]);
  const [reported, setReported] = useState<ReadonlyMap<string, SessionState>>(new Map());
  const onState = useCallback((sessionId: string, state: SessionState | null) => {
    setReported((current) => {
      if (JSON.stringify(current.get(sessionId) ?? null) === JSON.stringify(state)) return current;
      const next = new Map(current);
      if (state === null) next.delete(sessionId);
      else next.set(sessionId, state);
      return next;
    });
  }, []);
  // The states are final, unread dot included, so the reducer only picks the strongest.
  const state = hiddenRowsMarkerState(
    conversations,
    conversations.map((row) => reported.get(row.id) ?? null),
    null,
    () => false,
  );
  return (
    <>
      {conversations.map((row) => (
        <HiddenSessionState
          key={row.id}
          conversation={row}
          sessionShowing={row.id === openSessionId}
          onState={onState}
        />
      ))}
      <PinStateMarker state={state} testId="pinned-spaces-hidden-state" />
    </>
  );
}

/** Lists the next page of pins, carrying the state of the pins it hides. */
function PinnedSpacesShowMoreRow({
  hiddenPins,
  openSessionId,
  onShowMore,
}: {
  hiddenPins: readonly PinnedSpace[];
  openSessionId: string | null;
  onShowMore: () => void;
}) {
  return (
    <li className="group/pin relative">
      <button
        type="button"
        data-testid="pinned-spaces-show-more"
        onClick={onShowMore}
        className={cn(
          SIDEBAR_ROW,
          "flex w-full cursor-pointer items-center pl-8 text-left text-muted-foreground transition-colors mobile-touch-target",
          "focus-visible:ring-inset",
          "group-has-[[data-marker=dot]]/pin:pr-8 group-has-[[data-marker=tag]]/pin:pr-29",
          SIDEBAR_HOVER_HIGHLIGHT,
        )}
      >
        Show more
      </button>
      <HiddenPinsMarker pins={hiddenPins} openSessionId={openSessionId} />
    </li>
  );
}

/** Space's own row; folded, it carries the state of the pins it hides. */
function SpacesNavRow({
  active,
  hiddenPins,
  openSessionId,
  disclosure,
  onNavigate,
}: {
  active: boolean;
  hiddenPins: readonly PinnedSpace[];
  openSessionId: string | null;
  disclosure: { expanded: boolean; onToggle: () => void } | undefined;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
}) {
  return (
    <div className="relative">
      <PrimaryNavLink
        navItemId="spaces"
        to={SPACES_PATH}
        label="Spaces"
        icon={SPACES_ICON}
        active={active}
        onClick={onNavigate}
        componentId="sidebar.spaces"
        testId="spaces-nav"
        disclosure={disclosure && { ...disclosure, label: "pinned spaces" }}
      />
      {/* Reserves the pinned list's scrollbar gutter, so the marker lines up with its rows'. */}
      <div
        className={cn(
          "pointer-events-none absolute inset-0 overflow-hidden",
          PINNED_LIST_SCROLLBAR,
        )}
      >
        <HiddenPinsMarker pins={hiddenPins} openSessionId={openSessionId} />
      </div>
    </div>
  );
}

export function SpaceSidebarNav({
  active,
  onNavigate,
  hidden = false,
}: {
  /** Whether a Space page is open. */
  active: boolean;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /** The user hid Spaces from the sidebar: its row and pins don't render, but syncing goes on. */
  hidden?: boolean;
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
  // Held here and saved apart, so folding works even where storage refuses the write. A
  // change saved by another window still comes through.
  const savedCollapsed = collapsedPreference.use();
  const [collapsed, setCollapsed] = useState(savedCollapsed);
  useEffect(() => setCollapsed(savedCollapsed), [savedCollapsed]);
  const toggleCollapsed = () => {
    setCollapsed(!collapsed);
    collapsedPreference.write(!collapsed);
  };
  const { open: openInPlace, openingId } = useOpenSpaceInPlace();
  if (!enabled || hidden) return null;
  const pinned = shelf.data?.pinned ?? [];
  const isCurrent = (pinId: string) =>
    rebasePath(spaceBoardPath(pinId)) === pathname || fullScreenId === pinId;
  const current = pinned.find((pin) => isCurrent(pin.id)) ?? null;
  const spaceCurrent = (active || fullScreenId !== null) && current === null;
  const rowProps = { isCurrent, openSessionId, onNavigate, openInPlace, openingId };
  return (
    <>
      <SpacesNavRow
        active={spaceCurrent}
        // Folded, the list keeps only the open pin, as a folded project keeps its open session.
        hiddenPins={collapsed ? pinned.filter((pin) => pin !== current) : []}
        openSessionId={openSessionId}
        disclosure={
          pinned.length > 0 ? { expanded: !collapsed, onToggle: toggleCollapsed } : undefined
        }
        onNavigate={onNavigate}
      />
      {collapsed ? (
        current && <PinnedSpacesList pins={[current]} currentId={current.id} {...rowProps} />
      ) : (
        <PagedPinnedSpaces pinned={pinned} currentId={current?.id ?? null} {...rowProps} />
      )}
    </>
  );
}

interface PinnedRowProps {
  isCurrent: (pinId: string) => boolean;
  openSessionId: string | null;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /** Opens a pin's space without leaving the page while its session is looked up. */
  openInPlace: (spaceId: string) => void;
  /** The pin whose space is being opened. */
  openingId: string | null;
}

/** The expanded list: a page of pins behind Show more, from the first page on each expand. */
function PagedPinnedSpaces({
  pinned,
  currentId,
  ...rowProps
}: PinnedRowProps & { pinned: PinnedSpace[]; currentId: string | null }) {
  // The open pin's page always shows.
  const display = useSidebarDisplayPagination(
    pinned,
    "pinned-spaces",
    PINNED_SPACES_PAGE_SIZE,
    false,
    noFurtherPages,
    pinned.findIndex((pin) => pin.id === currentId),
  );
  const hiddenPins = pinned.slice(display.rows.length);
  return (
    <PinnedSpacesList
      pins={display.rows}
      currentId={currentId}
      footer={
        display.hasMore && (
          <PinnedSpacesShowMoreRow
            hiddenPins={hiddenPins}
            openSessionId={rowProps.openSessionId}
            onShowMore={() => void display.loadMore()}
          />
        )
      }
      {...rowProps}
    />
  );
}

function PinnedSpacesList({
  pins,
  currentId,
  footer,
  isCurrent,
  openSessionId,
  onNavigate,
  openInPlace,
  openingId,
}: PinnedRowProps & {
  pins: readonly PinnedSpace[];
  currentId: string | null;
  footer?: ReactNode;
}) {
  // A list that mounts (spaces coming back, a fold or an expand) shows its current row again.
  const listRef = useCurrentRowInView(currentId);
  if (pins.length === 0) return null;
  return (
    <ul
      ref={listRef}
      className={cn(
        "relative m-0 flex shrink-0 list-none flex-col overflow-x-hidden overflow-y-auto overscroll-contain p-0",
        PINNED_LIST_MAX_HEIGHT,
        PINNED_LIST_SCROLLBAR,
      )}
      aria-label="Pinned spaces"
    >
      {pins.map((pin) => (
        <PinnedSpaceRow
          key={pin.id}
          pin={pin}
          current={isCurrent(pin.id)}
          openSessionId={openSessionId}
          onNavigate={onNavigate}
          onOpen={openInPlace}
          opening={openingId === pin.id}
        />
      ))}
      {footer}
    </ul>
  );
}

function noFurtherPages() {
  return undefined;
}
