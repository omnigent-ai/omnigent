// Session space tabs and the space beside New session.
import {
  type ReactNode,
  lazy,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { MaximizeIcon, MessageSquareIcon, PanelsTopLeftIcon, XIcon } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useViewerId } from "@/hooks/useViewerId";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { emitOmnigentAnalytics } from "@/lib/analyticsEmit";
import { useLocation, useNavigate, useRebasePath, useReplaceSearchParams } from "@/lib/routing";
import { readSessionWorkspaceState, saveSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  SPACE_FULL_SCREEN_PARAM,
  clearSpaceRailRequest,
  endSpaceOpening,
  spaceCount,
  noteSpaceFullScreenUnavailable,
  rememberSpaceFullScreen,
  rememberSpaceFullScreenInSession,
  requestSpaceRailTab,
  sessionSpaceOpensFullScreen,
  setFullScreenSpace,
  setShownSpaceId,
  setSpaceNewSessionTabMaximized,
  useSpaceRailRequest,
  noteSpaceHandoffCover,
  type SpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { cn } from "@/lib/utils";
import { MobilePanelDrawer, useMobilePanelHeaderTarget } from "@/shell/MobilePanelDrawer";
import { SidebarOpenButton } from "@/shell/SidebarOpenButton";
import { scrollTabIntoView } from "@/shell/WorkspaceTabsScroller";
import { type Space, type SpaceContent, createSpace, deleteSpace } from "@/spaces/api/spaceApi";
import { composeSpaceBuildPrompt, spaceNameFrom } from "@/spaces/host/spaceBuild";
import { SPACE_START_PARAM, sessionIdFromPath } from "@/spaces/host/spacePages";
import {
  mayHaveBeenDelivered,
  openSpaceSession,
  spaceIdFromRailKey,
  spaceRailKey,
} from "@/spaces/host/spaceSession";
import { SpaceDescribeForm } from "./SpaceDescribeForm";
import { SpaceActions, SpaceName, SpacePinButton } from "./SpaceToolbar";
import { SpaceUnavailable } from "./SpaceUnavailable";
import { SpaceView } from "./SpaceView";
import {
  type UnfinishedSpaceBuild,
  setSpaceDraft,
  setSpaceDraftText,
  setUnfinishedSpaceBuild,
  spaceDraftText,
  unfinishedSpaceBuild,
  useHasSpaceDraft,
  spaceBuildRun,
} from "./spaceDrafts";
import { useSpaceNavigate } from "./spaceNavigation";
import {
  invalidateSpaces,
  isSpaceUnavailable,
  useLinkedSpacesSync,
  useRevealSpaceInSession,
  useSessionSpaceChoices,
  useSessionSpacesQuery,
  useShowSpaceInSession,
  useSpacesEnabled,
  useSpace,
} from "./spaceQueries";
import { leaveSpaceStart, noteSpaceStartFullScreen } from "./useAdoptStartedSpaceSession";
import { SpaceDraftBadge } from "../host/SpaceComposerPopover";
import { SpaceOpenSessionButton } from "./SpaceOpenSessionButton";

const SpaceTemplatesSection = lazy(() =>
  import("./SpaceTemplateGallery").then((m) => ({ default: m.SpaceTemplatesSection })),
);

export const SPACE_DRAFT_KEY = "space-draft";
const DRAFT_LABEL = "New space";
/** The × on a session's space tab: it hides the space from this session only. */
export const HIDE_SPACE_LABEL = "Hide from this session";

export interface SpaceRailTab {
  /** Unique within the panel, for example `space:<id>`. */
  key: string;
  label: string;
}

/** An entry the panel's "Open new" menu shows. */
export interface SpaceRailNewItem {
  key: string;
  label: string;
  /** Muted text after the label, such as "Hidden". */
  detail?: string;
  icon: typeof PanelsTopLeftIcon;
  onSelect: () => void;
}

/** How a space tab is shown. */
export interface SpaceTabView {
  /** Whether the viewer can see it now. A hidden space reads no tickets and asks nothing. */
  shown: boolean;
  /** Whether it fills the screen, alone in its panel. */
  fullScreen: boolean;
  /** In full screen, the panel's bar where the tab puts its controls; null otherwise. */
  toolbar: HTMLElement | null;
}

export interface SpaceRailTabState {
  tabs: SpaceRailTab[];
  newItems: SpaceRailNewItem[];
  /** The selected tab's key while it still exists, else null. */
  selected: string | null;
  /**
   * Whether the session's spaces are still loading, so a saved space tab can't be judged gone
   * yet.
   */
  loading: boolean;
  /** Whether the session's spaces have been listed at least once; a failed first fetch hasn't. */
  listKnown: boolean;
  select: (key: string) => void;
  /** Closes the tab, hiding its space from the session; `onHideSettled` hears how the hide went. */
  close: (key: string, options?: { onHideSettled?: (ok: boolean) => void }) => void;
  /** Whether the viewer can close the tabs. */
  canClose: boolean;
  /** On a phone: whether the selected space covers the session. */
  mobileOpen: boolean;
  /** On a phone: shows the session again. */
  closeMobile: () => void;
  /** The session the panel belongs to; null for New session. */
  sessionId?: string | null;
  render: (key: string, view: SpaceTabView) => ReactNode;
}

const NO_TABS: SpaceRailTab[] = [];
// How often a request switches the panel to its tab before giving up.
const MAX_SHOW_ATTEMPTS = 5;
// A shown request is kept this long, in case the session's saved tab restores after it.
const SHOWN_GRACE_MS = 1500;

/** A location's path and query, with the query in one form however it was written. */
function urlOf(pathname: string, search: string | URLSearchParams): string {
  return `${pathname}?${new URLSearchParams(search).toString()}`;
}

/** The space's tab content: its controls above it, or in the panel's bar in full screen. */
function SpaceRailPane({
  space,
  view,
  sessionId,
  onDeleted,
  onOpenSession,
}: {
  space: Space;
  view: SpaceTabView;
  /** The session it is shown beside; none beside New session. */
  sessionId?: string;
  onDeleted: () => void;
  /** Leaves full screen to show the session. */
  onOpenSession?: () => void;
}) {
  const queryClient = useQueryClient();
  const viewerId = useViewerId();
  const [content, setContent] = useState<SpaceContent | undefined>(undefined);
  return (
    <SpaceView
      space={space}
      sessionId={sessionId}
      ticketsViewerId={viewerId}
      ticketsActive={view.shown}
      onReloadSpace={() => invalidateSpaces(queryClient)}
      onContentLoaded={setContent}
      toolbarTarget={view.toolbar}
      fullScreen={view.fullScreen}
      onOpenSession={onOpenSession}
      renderToolbar={(commentsButton) => (
        <>
          <span className="flex min-w-0 flex-1 items-center">
            <SpaceName space={space} />
          </span>
          <SpacePinButton space={space} />
          {commentsButton}
          <SpaceActions
            space={space}
            content={content?.revision_id === space.published_revision ? content : undefined}
            onDeleted={onDeleted}
            shareInMenu={!view.fullScreen}
          />
        </>
      )}
    />
  );
}

// The open New space panes' Cancel, by session, for closing the tab to share it.
const draftCancels = new Map<string, () => void>();

/** Builds a new space in this session from a description, or makes one from a template. */
function SpaceDraftPane({ sessionId, view }: { sessionId: string; view: SpaceTabView }) {
  const navigate = useSpaceNavigate();
  const showInSession = useShowSpaceInSession();
  // Replaces this tab with the space's own.
  const openSpaceTab = (space: Space) => {
    setSpaceDraft(sessionId, false);
    requestSpaceRailTab(sessionId, spaceRailKey(space.id));
  };
  const show = (space: Space) =>
    showInSession.mutateAsync({ spaceId: space.id, sessionId, shown: true });
  // A build that failed after creating its space: Try again continues with that space
  // rather than leave it behind and make another. Kept per session, so it survives a visit to
  // another session.
  const unfinished = {
    get current() {
      return unfinishedSpaceBuild(sessionId);
    },
    set current(build: UnfinishedSpaceBuild | null) {
      setUnfinishedSpaceBuild(sessionId, build);
    },
  };
  // Cancel ends the build in progress: each step checks it is still the current one, and a
  // space it made after Cancel is deleted. Once the build message is on its way it can't be
  // taken back, so that step finishes and shows the space the session is building.
  const runs = spaceBuildRun(sessionId);
  // Forgets the failed build, deleting its space unless its build message may have reached
  // the session: then the session may be building it, so it stays in the viewer's spaces.
  const dropUnfinished = () => {
    const abandoned = unfinished.current;
    unfinished.current = null;
    if (abandoned && !abandoned.maybeDelivered) {
      void deleteSpace(abandoned.space.id).catch(() => undefined);
    }
  };
  const build = async (description: string) => {
    if (runs.delivering !== null) {
      // The last build's message is still on its way: another would send it twice, or drop
      // a space the session may be building.
      throw new Error("The last build is still being sent to the session; try again shortly");
    }
    const run = ++runs.run;
    const cancelled = () => run !== runs.run;
    let space = unfinished.current?.description === description ? unfinished.current.space : null;
    if (space === null) {
      // The description changed since the failed try: its space is not this one.
      dropUnfinished();
      const created = await createSpace(spaceNameFrom(description), undefined, {
        source: "session_rail",
      });
      if (cancelled()) {
        void deleteSpace(created.id).catch(() => undefined);
        return;
      }
      space = created;
      unfinished.current = { description, space };
    }
    await show(space);
    // Cancel already deleted the unfinished space.
    if (cancelled()) return;
    runs.delivering = run;
    // On its way, it may reach the session: kept rather than deleted until we know.
    unfinished.current = { description, space, maybeDelivered: true };
    try {
      await openSpaceSession(space, composeSpaceBuildPrompt(space, description), navigate, {
        deliver: true,
        reveal: false,
        railSessionId: sessionId,
      });
    } catch (error) {
      if (!mayHaveBeenDelivered(error)) {
        // It never arrived: Try again reuses it, and a cancel meanwhile is finished now.
        if (unfinished.current?.space.id === space.id) {
          unfinished.current = { description, space };
        }
        if (cancelled()) dropUnfinished();
        throw error;
      }
      throw error;
    } finally {
      if (runs.delivering === run) runs.delivering = null;
    }
    if (unfinished.current?.space.id === space.id) unfinished.current = null;
    // Delivered after a Cancel: the session builds it, but the form the viewer reopened
    // since stays theirs; the space shows up among the session's spaces.
    if (!cancelled()) openSpaceTab(space);
  };
  // Cancel leaves no half-made space behind, except one already being built.
  const cancel = () => {
    runs.run += 1;
    if (runs.delivering === null) dropUnfinished();
  };
  const cancelRef = useRef(cancel);
  cancelRef.current = cancel;
  useEffect(() => {
    const cancelThis = () => cancelRef.current();
    draftCancels.set(sessionId, cancelThis);
    return () => {
      if (draftCancels.get(sessionId) === cancelThis) draftCancels.delete(sessionId);
    };
  }, [sessionId]);
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-y-auto p-4">
      {/* Full screen hides the tab strip, so the bar names the tab. */}
      {view.toolbar &&
        createPortal(
          <span className="flex min-w-0 items-center gap-1.5 text-ui font-medium">
            <PanelsTopLeftIcon className="size-4 shrink-0 text-muted-foreground" />
            {DRAFT_LABEL}
          </span>,
          view.toolbar,
        )}
      <SpaceDescribeForm
        heading={DRAFT_LABEL}
        explanation="Say what it shows, what data it uses and what people do with it. This session builds it here, and its buttons send their work back to this session."
        onBuild={build}
        onCancel={() => {
          cancel();
          setSpaceDraft(sessionId, false);
        }}
        errorTitle="Couldn’t start building the space"
        initialDescription={spaceDraftText(sessionId)}
        onDescriptionChange={(text) => setSpaceDraftText(sessionId, text)}
      />
      {/* The description above is how this tab starts a blank one. */}
      <Suspense fallback={null}>
        <SpaceTemplatesSection
          minCardWidth={view.fullScreen ? 240 : 160}
          withoutBlank
          onCreated={async (space) => {
            await show(space);
            openSpaceTab(space);
          }}
          // One made from a shared template is shown beside this session the same way.
          onCreatedFromShared={async (space) => {
            await show(space);
            openSpaceTab(space);
          }}
        />
      </Suspense>
    </div>
  );
}

// The order each session's tabs were last shown in. The server lists a re-shown space last;
// keeping the order the viewer saw stops its tab from jumping to the end.
const tabOrders = new Map<string, readonly string[]>();

/** Forgets the tab orders; for tests. */
export function resetSpaceTabOrders(): void {
  tabOrders.clear();
}

function inShownOrder(sessionId: string, spaces: Space[] | undefined): Space[] | undefined {
  if (spaces === undefined) return undefined;
  const previous = tabOrders.get(sessionId) ?? [];
  const byId = new Map(spaces.map((space) => [space.id, space]));
  const kept = previous.filter((id) => byId.has(id));
  const added = spaces.map((space) => space.id).filter((id) => !kept.includes(id));
  const ordered = [...kept, ...added];
  tabOrders.set(sessionId, ordered);
  return ordered.map((id) => byId.get(id)!);
}

/** The tab to show when `key` goes: the one after it, else the one before it. */
function neighborOf(
  keys: readonly string[],
  key: string,
  remaining: readonly string[],
): string | null {
  const index = keys.indexOf(key);
  if (index < 0) return null;
  const candidates = [...keys.slice(index + 1), ...keys.slice(0, index).reverse()];
  return candidates.find((candidate) => remaining.includes(candidate)) ?? null;
}

function savedSpaceTab(conversationId: string): string | null {
  return readSessionWorkspaceState(conversationId).selectedSpaceKey ?? null;
}

/** Which space tab another owner has selected, and how the panel asks it to select one. */
export interface SpaceRailSelection {
  selected: string | null;
  /** Asks to select `key`'s tab; false while the owner has no tab for it yet. */
  onRequestSelect: (key: string) => boolean;
}

/** The pending request for tab `key` in `conversationId`, or null. */
function pendingRequestFor(conversationId: string, key: string): SpaceRailRequest | null {
  const requested = useSpaceRailRequest.getState().requested;
  return requested !== null && requested.conversationId === conversationId && requested.key === key
    ? requested
    : null;
}

/** Whether a request for any tab of `conversationId` is still pending. */
function hasRequestFor(conversationId: string): boolean {
  return useSpaceRailRequest.getState().requested?.conversationId === conversationId;
}

interface Chosen {
  conversationId: string;
  key: string | null;
  /**
   * Whether the chosen space fills the screen: the side panel's full screen on a desktop, or the
   * sheet covering the session on a phone. One state for both, so a layout change carries it
   * across instead of reading the other layout's state.
   */
  fullScreen: boolean;
}

/**
 * The space tabs of a session's side panel, and requests to show one. A request can come
 * before the panel lists the tab, or before the session's saved tab is restored, so it is tried
 * a few times until the panel shows the tab.
 */
export function useSpaceRailTabState(
  conversationId: string,
  {
    readOnly,
    showing,
    onShow,
    onReveal,
    maximized = false,
    onMaximizedChange,
    mobile = false,
    routed = true,
    panelOpen = true,
    selection,
  }: {
    readOnly: boolean;
    /** Whether the panel shows its space tab mode now. */
    showing: boolean;
    /** Makes the panel show its space tab mode. */
    onShow: () => void;
    /** Opens the panel when it is closed. */
    onReveal?: () => void;
    /** Whether the panel fills the screen. */
    maximized?: boolean;
    /** Puts the panel in or out of full screen. */
    onMaximizedChange?: (maximized: boolean) => void;
    /** A phone, which has no side panel: a space covers the session instead. */
    mobile?: boolean;
    /** Whether this is the page's own panel, which names its full screen space in the URL. */
    routed?: boolean;
    /** Whether the panel is open on the screen, so a shown space tab is seen. */
    panelOpen?: boolean;
    /**
     * Another owner's choice of tab, such as the tabs sidebar's strip. The panel then neither
     * keeps nor saves a choice, nor picks the next tab when one goes: it asks the owner instead.
     */
    selection?: SpaceRailSelection;
  },
): SpaceRailTabState {
  useLinkedSpacesSync();
  const enabled = useSpacesEnabled();
  const queryClient = useQueryClient();
  const showInSession = useShowSpaceInSession();
  const { spaces: listed, settled } = useSessionSpacesQuery(
    conversationId,
    !isTempConvId(conversationId),
  );
  const spaces = useMemo(() => inShownOrder(conversationId, listed), [conversationId, listed]);
  // Every space the session can show, hidden ones included, for the "Open new" menu.
  const { data: choices } = useSessionSpaceChoices(conversationId, !isTempConvId(conversationId));
  const reveal = useRevealSpaceInSession(conversationId);
  const draft = useHasSpaceDraft(conversationId) && enabled;
  const tabs = useMemo<SpaceRailTab[]>(() => {
    if (spaces === undefined && !draft) return NO_TABS;
    return [
      ...(spaces ?? []).map((space) => ({ key: spaceRailKey(space.id), label: space.name })),
      ...(draft ? [{ key: SPACE_DRAFT_KEY, label: DRAFT_LABEL }] : []),
    ];
  }, [draft, spaces]);
  // Until the server says whether it has spaces, a saved space tab may still come back.
  const loading = useServerInfo() === "loading" || (enabled && !settled);
  // Whether the session's spaces are known: a failed first load leaves them unknown.
  const listKnown = !enabled || isTempConvId(conversationId) || listed !== undefined;

  // The panel isn't keyed by session, so a switch reads the next session's saved tab at once.
  const controlled = selection !== undefined;
  const [chosenState, setChosen] = useState<Chosen>(() => ({
    conversationId,
    key: controlled ? null : savedSpaceTab(conversationId),
    fullScreen: false,
  }));
  let chosen = chosenState;
  if (chosen.conversationId !== conversationId) {
    // A session the panel's full screen already covers keeps covering it on a desktop.
    chosen = {
      conversationId,
      key: controlled ? null : savedSpaceTab(conversationId),
      fullScreen: !mobile && maximized && showing,
    };
    setChosen(chosen);
  }
  // Leaves `fullScreen` as it is unless the caller says otherwise: a tab switch on a desktop keeps
  // the panel's full screen, and on a phone a tab opens its sheet.
  const requestSelectRef = useRef(selection?.onRequestSelect);
  requestSelectRef.current = selection?.onRequestSelect;
  const choose = useCallback(
    (key: string | null, fullScreen?: boolean) => {
      const requestSelect = requestSelectRef.current;
      setChosen((current) => ({
        conversationId,
        key: requestSelect ? null : key,
        fullScreen: fullScreen ?? (current.conversationId === conversationId && current.fullScreen),
      }));
      if (!requestSelect) saveSessionWorkspaceState(conversationId, { selectedSpaceKey: key });
      else if (key !== null) requestSelect(key);
    },
    [conversationId],
  );
  const chosenKey = controlled ? selection.selected : chosen.key;
  // When the chosen space goes (deleted, or no longer shared or shown here), the tab next to it
  // takes its place in the same render, so the panel never falls back to another kind of tab.
  const lastTabsRef = useRef<{ conversationId: string; keys: string[] } | null>(null);
  const tabKeys = tabs.map((tab) => tab.key);
  const last = lastTabsRef.current;
  const gone =
    chosenKey !== null &&
    !tabKeys.includes(chosenKey) &&
    !loading &&
    last?.conversationId === conversationId &&
    last.keys.includes(chosenKey);
  // Another owner picks the tab that takes a gone space's place itself.
  const selected =
    chosenKey !== null && tabKeys.includes(chosenKey)
      ? chosenKey
      : gone && chosenKey !== null && !controlled
        ? neighborOf(last.keys, chosenKey, tabKeys)
        : null;
  // A space that filled the screen gives the screen back to the session when it goes.
  const fullScreen = selected !== null && !gone && chosen.fullScreen;
  const mobileOpen = mobile && fullScreen;

  const onShowRef = useRef(onShow);
  onShowRef.current = onShow;
  const onRevealRef = useRef(onReveal);
  onRevealRef.current = onReveal;
  const onMaximizedChangeRef = useRef(onMaximizedChange);
  onMaximizedChangeRef.current = onMaximizedChange;
  const fullScreenRef = useRef(fullScreen);
  fullScreenRef.current = fullScreen;
  // Whether the panel fills the screen for its space tabs, even once the selected one is gone.
  const panelFullScreenRef = useRef(false);
  panelFullScreenRef.current = chosen.fullScreen;
  const closeMobile = useCallback(() => {
    // A request still kept would show the space again.
    clearSpaceRailRequest();
    setChosen((current) => ({ ...current, fullScreen: false }));
  }, []);
  // The panel toggles full screen, so a second leave before it re-renders would enter it again.
  const leftFullScreenRef = useRef(false);
  useEffect(() => {
    leftFullScreenRef.current = false;
  }, [maximized]);
  const leaveFullScreen = useCallback(() => {
    if (mobile) {
      closeMobile();
    } else if (!leftFullScreenRef.current) {
      leftFullScreenRef.current = true;
      setChosen((current) => ({ ...current, fullScreen: false }));
      onMaximizedChangeRef.current?.(false);
    }
  }, [mobile, closeMobile]);

  // Carry full screen across layout changes; otherwise follow the desktop panel.
  const layoutMobileRef = useRef(mobile);
  useEffect(() => {
    const switched = layoutMobileRef.current !== mobile;
    layoutMobileRef.current = mobile;
    if (mobile) return;
    if (switched) {
      if (fullScreenRef.current) {
        // A no-op for the tabs sidebar, which isn't used on phone layouts.
        if (!showing) onShowRef.current();
        if (!maximized) onMaximizedChangeRef.current?.(true);
      } else if (maximized && showing) {
        onMaximizedChangeRef.current?.(false);
      }
      return;
    }
    // The viewer toggled the panel's full screen, or showed another tab.
    const desktopFullScreen = maximized && showing;
    setChosen((current) =>
      current.fullScreen === desktopFullScreen
        ? current
        : { ...current, fullScreen: desktopFullScreen },
    );
  }, [mobile, maximized, showing]);

  const requested = useSpaceRailRequest((state) => state.requested);
  const attemptsRef = useRef<{ request: unknown; count: number; maximized: boolean }>({
    request: null,
    count: 0,
    maximized: false,
  });
  // The request another owner was last asked to select a tab for.
  const askedOwnerRef = useRef<unknown>(null);
  useEffect(() => {
    if (requested === null || requested.conversationId !== conversationId) return undefined;
    if (!tabs.some((tab) => tab.key === requested.key)) return undefined;
    // Another owner selects the tab first; the request goes on after that. It's asked once per
    // request, or not at all when its tab is already selected: it waits for a tab still opening,
    // and a later pick of another tab is the viewer's.
    const requestSelect = requestSelectRef.current;
    if (requestSelect) {
      const asked = askedOwnerRef.current === requested;
      askedOwnerRef.current = requested;
      if (chosenKey !== requested.key) {
        if (!asked) requestSelect(requested.key);
        return undefined;
      }
    }
    if (attemptsRef.current.request !== requested)
      attemptsRef.current = { request: requested, count: 0, maximized: false };
    // Full screen is asked for once: leaving it afterwards is the viewer's choice. A phone
    // reads only its sheet, since the desktop panel's maximized state can outlive it.
    if (
      mobile
        ? chosen.fullScreen
        : requested.maximize === undefined
          ? true
          : requested.maximize
            ? maximized || chosen.fullScreen
            : !maximized
    )
      attemptsRef.current.maximized = true;
    const onTab = chosen.conversationId === conversationId && chosenKey === requested.key;
    // A phone shows a requested space over the session, its only way to show one. Once the
    // sheet has covered the session for this request, closing it is the viewer's choice too.
    const shown = mobile
      ? onTab && (chosen.fullScreen || attemptsRef.current.maximized)
      : showing && onTab && attemptsRef.current.maximized;
    if (attemptsRef.current.count >= MAX_SHOW_ATTEMPTS) {
      clearSpaceRailRequest();
      // The space never came up here, so the opening screen (if one is showing) gives way.
      const requestedSpace = spaceIdFromRailKey(requested.key);
      if (requestedSpace !== null) endSpaceOpening(requestedSpace);
      return undefined;
    }
    if (shown) {
      const timer = setTimeout(clearSpaceRailRequest, SHOWN_GRACE_MS);
      return () => clearTimeout(timer);
    }
    attemptsRef.current.count += 1;
    if (mobile) {
      choose(requested.key, true);
      return undefined;
    }
    const entersFullScreen = requested.maximize === true && !attemptsRef.current.maximized;
    const exitsFullScreen =
      requested.maximize === false && maximized && !attemptsRef.current.maximized;
    choose(requested.key, entersFullScreen ? true : exitsFullScreen ? false : undefined);
    onShowRef.current();
    onRevealRef.current?.();
    if (entersFullScreen) onMaximizedChangeRef.current?.(true);
    else if (exitsFullScreen) onMaximizedChangeRef.current?.(false);
    return undefined;
  }, [requested, conversationId, tabs, showing, chosen, chosenKey, maximized, mobile, choose]);

  // Space code takes its tab out of full screen when it hands the session something to see,
  // such as a quote in the composer.
  const exitFullScreen = useSpaceRailRequest((state) => state.exitFullScreen);
  useEffect(() => {
    if (exitFullScreen === null || exitFullScreen.conversationId !== conversationId) return;
    useSpaceRailRequest.setState({ exitFullScreen: null });
    if (fullScreenRef.current) leaveFullScreen();
  }, [exitFullScreen, conversationId, leaveFullScreen]);

  // Saves the tab that took a gone space's place, and leaves its full screen.
  useEffect(() => {
    if (!loading) lastTabsRef.current = { conversationId, keys: tabs.map((tab) => tab.key) };
    if (!gone) return;
    if (panelFullScreenRef.current) leaveFullScreen();
    if (!controlled) choose(selected);
  }, [tabs, loading, conversationId, gone, selected, choose, leaveFullScreen, controlled]);

  // The URL names the space filling the screen: a link, reload or Forward to it opens it so.
  const location = useLocation();
  const replaceSearchParams = useReplaceSearchParams();
  const urlSpace = routed
    ? new URLSearchParams(location.search).get(SPACE_FULL_SCREEN_PARAM)
    : null;
  const fullScreenSpaceId = fullScreen && selected !== null ? spaceIdFromRailKey(selected) : null;
  const handledUrlRef = useRef<string | null>(null);
  // A URL naming a space this panel can't show leaves the session showing; the page then
  // marks its messages read again.
  const urlSpaceUnavailable =
    urlSpace !== null && !loading && !tabKeys.includes(spaceRailKey(urlSpace));
  useEffect(() => {
    if (!routed) return;
    noteSpaceFullScreenUnavailable(
      urlSpaceUnavailable && urlSpace !== null ? { conversationId, spaceId: urlSpace } : null,
    );
  }, [routed, urlSpaceUnavailable, urlSpace, conversationId]);
  // The session this panel is for, and the URL's space, as the show is asked for.
  const conversationRef = useRef(conversationId);
  conversationRef.current = conversationId;
  const navigationRef = useRef<string | null>(null);
  navigationRef.current = urlSpace === null ? null : `${location.key}\n${urlSpace}`;
  // The tab request a URL's show asked for, while the show is on its way.
  const urlRequestRef = useRef<SpaceRailRequest | null>(null);
  useEffect(
    () => () => {
      const pending = urlRequestRef.current;
      urlRequestRef.current = null;
      if (pending !== null && useSpaceRailRequest.getState().requested === pending)
        clearSpaceRailRequest();
    },
    [location.key, conversationId],
  );
  // The URL this panel last wrote naming its full screen space, and the location it replaced.
  const fullScreenUrlWriteRef = useRef<{ fromKey: string; url: string } | null>(null);
  useEffect(() => {
    // The first location after that write is the write itself, not a link asking for the space.
    const write = fullScreenUrlWriteRef.current;
    const writeLanded = write !== null && write.fromKey !== location.key;
    if (writeLanded) fullScreenUrlWriteRef.current = null;
    const isOwnWrite = writeLanded && write.url === urlOf(location.pathname, location.search);
    if (urlSpace === null) {
      handledUrlRef.current = null;
      return;
    }
    const marker = `${location.key}\n${urlSpace}`;
    if (handledUrlRef.current === marker) return;
    if (isOwnWrite) {
      handledUrlRef.current = marker;
      // The full screen changed before the write landed, as when its space went: the URL follows
      // it, so a reload or Back doesn't show a gone space again.
      if (fullScreenSpaceId !== urlSpace) {
        const params = new URLSearchParams(location.search);
        if (fullScreenSpaceId === null) params.delete(SPACE_FULL_SCREEN_PARAM);
        else {
          params.set(SPACE_FULL_SCREEN_PARAM, fullScreenSpaceId);
          fullScreenUrlWriteRef.current = {
            fromKey: location.key,
            url: urlOf(location.pathname, params),
          };
        }
        replaceSearchParams(params);
      }
      return;
    }
    // Asked for only once the session's spaces are known, and only with spaces on: a stale
    // link, or one on a server without spaces, never opens the workspace for nothing.
    if (loading || !enabled) return;
    handledUrlRef.current = marker;
    const key = spaceRailKey(urlSpace);
    if (!tabKeys.includes(key)) {
      // A space this session doesn't show (hidden from it, or not listed yet): the link shows
      // it again, as a link to a hidden space should, without taking its actions from the
      // session they belong to. A space the viewer can't read is refused, and the session shows.
      // Showing keeps the space's action session where it is. A later navigation or tab
      // choice supersedes this request.
      requestSpaceRailTab(conversationId, key, { maximize: true });
      const request = useSpaceRailRequest.getState().requested;
      urlRequestRef.current = request;
      showInSession
        .mutateAsync({
          spaceId: urlSpace,
          sessionId: conversationId,
          shown: true,
          handlesActions: false,
        })
        .catch(() => {
          if (useSpaceRailRequest.getState().requested === request) clearSpaceRailRequest();
          endSpaceOpening(urlSpace);
          if (navigationRef.current === marker)
            toast.error("This space can't be shown in this session");
        });
      return;
    }
    if (fullScreenSpaceId === urlSpace) return;
    requestSpaceRailTab(conversationId, key, { maximize: true });
  }, [
    urlSpace,
    location.key,
    location.pathname,
    location.search,
    conversationId,
    fullScreenSpaceId,
    replaceSearchParams,
    mobile,
    loading,
    enabled,
    tabKeys,
    showInSession,
  ]);
  // Entering or leaving full screen updates the URL in place; the history entry stays the same.
  const shownFullScreenRef = useRef<string | null>(null);
  useEffect(() => {
    const previous = shownFullScreenRef.current;
    shownFullScreenRef.current = fullScreenSpaceId;
    if (!routed || previous === fullScreenSpaceId) return;
    const params = new URLSearchParams(location.search);
    const current = params.get(SPACE_FULL_SCREEN_PARAM);
    if (fullScreenSpaceId !== null && current !== fullScreenSpaceId) {
      params.set(SPACE_FULL_SCREEN_PARAM, fullScreenSpaceId);
      fullScreenUrlWriteRef.current = {
        fromKey: location.key,
        url: urlOf(location.pathname, params),
      };
      replaceSearchParams(params);
    } else if (fullScreenSpaceId === null && previous !== null && current === previous) {
      params.delete(SPACE_FULL_SCREEN_PARAM);
      replaceSearchParams(params);
    }
    // Only a change of the full screen space writes the URL.
  }, [fullScreenSpaceId]); // eslint-disable-line react-hooks/exhaustive-deps
  // The sidebar marks the space filling the screen.
  useEffect(() => {
    if (routed) setFullScreenSpace(fullScreenSpaceId);
  }, [routed, fullScreenSpaceId]);
  useEffect(
    () => () => {
      if (routed) setFullScreenSpace(null);
    },
    [routed],
  );

  const byKey = useMemo(
    () => new Map((spaces ?? []).map((space) => [spaceRailKey(space.id), space])),
    [spaces],
  );
  // A space tab the panel shows is a page view, once each time it becomes the shown tab. On a phone
  // the tab shows in the drawer, which is open only while the space is full screen.
  const railSpaceId = selected === null ? null : spaceIdFromRailKey(selected);
  // Remember desktop full-screen toggles while viewing the same space in the same session, so
  // switching to another menu and returning restores its mode without losing it on unmount. A
  // change a request asked for is not a toggle, so it isn't remembered.
  const observedDesktopModeRef = useRef<{
    conversationId: string;
    spaceId: string;
    maximized: boolean;
  } | null>(null);
  // The request whose full screen change has been seen. Its change isn't a toggle; any later one is.
  const consumedRequestRef = useRef<SpaceRailRequest | null>(null);
  useEffect(() => {
    if (!routed || mobile || !showing || railSpaceId === null) {
      observedDesktopModeRef.current = null;
      return;
    }
    const prev = observedDesktopModeRef.current;
    if (
      prev !== null &&
      prev.conversationId === conversationId &&
      prev.spaceId === railSpaceId &&
      prev.maximized !== maximized
    ) {
      const request = pendingRequestFor(conversationId, spaceRailKey(railSpaceId));
      const asked =
        request !== null &&
        request.maximize === maximized &&
        consumedRequestRef.current !== request;
      if (!asked) rememberSpaceFullScreenInSession(conversationId, railSpaceId, maximized);
      if (request !== null) consumedRequestRef.current = request;
    }
    observedDesktopModeRef.current = { conversationId, spaceId: railSpaceId, maximized };
  }, [routed, mobile, showing, conversationId, railSpaceId, maximized]);
  // The space the page's own panel shows, so a full screen toggle leaves the left sidebar alone.
  const shownSpaceId = routed && !mobile && showing ? railSpaceId : null;
  useEffect(() => {
    setShownSpaceId(shownSpaceId);
  }, [shownSpaceId]);
  useEffect(() => () => setShownSpaceId(null), []);
  // Opening a session whose panel shows a space takes that session's own full screen mode for the
  // space, docked when it has none. It waits for the session's spaces to load, so a failed first
  // load doesn't use up the choice. A request, a link or a choice the viewer made since the session
  // opened decides instead.
  const restoreRef = useRef<{ conversationId: string; done: boolean } | null>(null);
  const viewerChoseRef = useRef(false);
  useEffect(() => {
    if (restoreRef.current?.conversationId !== conversationId) {
      restoreRef.current = { conversationId, done: false };
      viewerChoseRef.current = false;
    }
    if (restoreRef.current.done || loading || !listKnown) return;
    restoreRef.current.done = true;
    if (
      !routed ||
      mobile ||
      !showing ||
      !panelOpen ||
      selected === null ||
      urlSpace !== null ||
      maximized ||
      viewerChoseRef.current
    ) {
      return;
    }
    const spaceId = spaceIdFromRailKey(selected);
    if (spaceId === null || hasRequestFor(conversationId)) return;
    if (sessionSpaceOpensFullScreen(conversationId, spaceId)) {
      requestSpaceRailTab(conversationId, selected, { maximize: true });
    }
  }, [
    conversationId,
    loading,
    listKnown,
    routed,
    mobile,
    showing,
    panelOpen,
    selected,
    urlSpace,
    maximized,
  ]);
  const spaceTabShown = (mobile ? mobileOpen : showing && panelOpen) && railSpaceId !== null;
  useEffect(() => {
    if (spaceTabShown) emitOmnigentAnalytics({ type: "page_view", pageId: "spaces.panel" });
  }, [conversationId, selected, spaceTabShown]);
  const newItems = useMemo<SpaceRailNewItem[]>(() => {
    const create: SpaceRailNewItem[] =
      readOnly || spaces === undefined
        ? []
        : [
            {
              key: "new-space",
              label: "Space",
              icon: PanelsTopLeftIcon,
              onSelect: () => {
                setSpaceDraft(conversationId, true);
                requestSpaceRailTab(conversationId, SPACE_DRAFT_KEY);
              },
            },
          ];
    // The spaces this session can show, hidden ones included: choosing one brings its tab back.
    const shows: SpaceRailNewItem[] = (choices ?? []).map((choice) => ({
      key: `show-space:${choice.id}`,
      label: choice.name,
      detail: choice.shown ? undefined : "Hidden",
      icon: PanelsTopLeftIcon,
      onSelect: () => void reveal(choice),
    }));
    return [...create, ...shows];
  }, [choices, conversationId, readOnly, reveal, spaces]);

  // The panel's body for a tab key: a draft, or the space it names.
  const renderSpaceTabBody = (key: string, view: SpaceTabView): ReactNode => {
    if (key === SPACE_DRAFT_KEY)
      // Keyed by session: a draft's text and its unfinished build belong to one session.
      return <SpaceDraftPane key={conversationId} sessionId={conversationId} view={view} />;
    const space = byKey.get(key);
    return space ? (
      <SpaceRailPane
        key={space.id}
        space={space}
        view={view}
        sessionId={conversationId}
        onOpenSession={view.fullScreen ? leaveFullScreen : undefined}
        onDeleted={() => {
          // Deleting it from full screen shows the session, docked, with the tab next to it.
          if (panelFullScreenRef.current) leaveFullScreen();
          invalidateSpaces(queryClient);
        }}
      />
    ) : null;
  };

  return {
    tabs,
    newItems,
    selected,
    loading,
    listKnown,
    select: (key) => {
      // The viewer's own choice ends any request still being kept.
      viewerChoseRef.current = true;
      clearSpaceRailRequest();
      choose(key, mobile ? true : undefined);
      if (!mobile) onShowRef.current();
    },
    close: (key, options) => {
      clearSpaceRailRequest();
      // Another owner already moved its selection off the closed tab.
      if (selected === key && !controlled) {
        // The tab next to it takes its place, as browser tabs do.
        const keys = tabs.map((tab) => tab.key);
        const next = neighborOf(
          keys,
          key,
          keys.filter((other) => other !== key),
        );
        if (next === null && fullScreen) leaveFullScreen();
        choose(next, next === null ? false : undefined);
      }
      if (key === SPACE_DRAFT_KEY) {
        // Closing the tab cancels its build, as Cancel does.
        draftCancels.get(conversationId)?.();
        setSpaceDraft(conversationId, false);
        return;
      }
      const spaceId = spaceIdFromRailKey(key);
      if (spaceId !== null)
        showInSession.mutateAsync({ spaceId, sessionId: conversationId, shown: false }).then(
          () => options?.onHideSettled?.(true),
          () => options?.onHideSettled?.(false),
        );
    },
    // A viewer's own shelf: anyone who can read the session hides spaces beside it for
    // themselves, even where they can't build one there.
    canClose: true,
    mobileOpen,
    closeMobile,
    sessionId: isTempConvId(conversationId) ? null : conversationId,
    render: (key, view) => (
      <div
        role="tabpanel"
        id={spaceRailPanelId(key)}
        aria-label={tabs.find((tab) => tab.key === key)?.label ?? "Space"}
        className="flex min-h-0 flex-1 flex-col"
      >
        {renderSpaceTabBody(key, view)}
      </div>
    ),
  };
}

// Element ids for a space tab and the panel its space fills. Keys can hold ":", so map them.
function spaceRailTabId(key: string): string {
  return `space-rail-tab-${key.replace(/[^\w-]/g, "_")}`;
}

function spaceRailPanelId(key: string): string {
  return `space-rail-panel-${key.replace(/[^\w-]/g, "_")}`;
}

const TAB_CLASS =
  "flex h-[24px] shrink-0 items-center gap-[6px] rounded-md px-2 text-ui font-medium leading-5 transition-colors";
const ACTIVE_TAB_CLASS =
  "bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] text-foreground";
const INACTIVE_TAB_CLASS =
  "text-muted-foreground hover:bg-[color-mix(in_srgb,var(--muted-foreground)_15%,var(--card))] hover:text-foreground";

/** The space tabs in the panel's tab strip, drawn like its side chat tabs. */
export function SpaceRailTabStrip({
  state,
  active,
}: {
  state: SpaceRailTabState;
  /** Whether a space tab is the panel's selection. */
  active: boolean;
}) {
  const activeRef = useRef<HTMLDivElement | null>(null);
  const tabButtons = useRef(new Map<string, HTMLButtonElement>());
  useEffect(() => {
    // Moves only the strip, not the page, to show the tab.
    if (active) scrollTabIntoView(activeRef.current);
  }, [active, state.selected]);
  if (state.tabs.length === 0) return null;
  // Roving tab stop: the selected tab, or the first when none is selected.
  const tabStopKey = state.tabs.some((tab) => tab.key === state.selected)
    ? state.selected
    : state.tabs[0].key;
  // Arrow keys and Home/End move focus between tabs. Enter or Space selects, as a click does.
  const focusTabAt = (index: number, key: string) => {
    const last = state.tabs.length - 1;
    let target: number | null = null;
    if (key === "ArrowRight") target = index === last ? 0 : index + 1;
    else if (key === "ArrowLeft") target = index === 0 ? last : index - 1;
    else if (key === "Home") target = 0;
    else if (key === "End") target = last;
    if (target === null) return false;
    tabButtons.current.get(state.tabs[target].key)?.focus();
    return true;
  };
  return (
    <div role="tablist" aria-label="Spaces" className="flex items-center gap-0.5">
      {state.tabs.map(({ key, label }, index) => {
        const isActive = active && state.selected === key;
        // A draft's × cancels its build rather than hiding anything.
        const hideLabel = key === SPACE_DRAFT_KEY ? `Close ${label}` : HIDE_SPACE_LABEL;
        return (
          <div
            key={key}
            ref={isActive ? activeRef : null}
            data-testid="space-rail-tab"
            className={cn(TAB_CLASS, isActive ? ACTIVE_TAB_CLASS : INACTIVE_TAB_CLASS)}
          >
            <button
              ref={(element) => {
                if (element) tabButtons.current.set(key, element);
                else tabButtons.current.delete(key);
              }}
              id={spaceRailTabId(key)}
              type="button"
              role="tab"
              aria-selected={isActive}
              aria-controls={spaceRailPanelId(key)}
              tabIndex={key === tabStopKey ? 0 : -1}
              title={label}
              className="flex min-w-0 items-center gap-1"
              onKeyDown={(event) => {
                if (!focusTabAt(index, event.key)) return;
                event.preventDefault();
              }}
              onAuxClick={(event) => {
                if (event.button === 1 && state.canClose) {
                  event.preventDefault();
                  state.close(key);
                }
              }}
              onClick={() => state.select(key)}
            >
              <PanelsTopLeftIcon className="size-4 shrink-0" />
              <span className="max-w-[16ch] truncate">{label}</span>
            </button>
            {state.canClose && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label={hideLabel}
                    className="flex size-4 items-center justify-center rounded hover:bg-muted"
                    onClick={() => state.close(key)}
                  >
                    <XIcon className="size-3" />
                  </button>
                </TooltipTrigger>
                <TooltipContent side="bottom">{hideLabel}</TooltipContent>
              </Tooltip>
            )}
          </div>
        );
      })}
    </div>
  );
}

/** A phone's space: it covers the session, with its controls in the drawer's header. */
function SpaceMobileBody({ state }: { state: SpaceRailTabState }) {
  const header = useMobilePanelHeaderTarget();
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  if (state.selected === null) return null;
  return (
    <>
      {header?.title &&
        createPortal(
          <div data-mobile-panel-title className="flex min-w-0 items-center gap-1">
            <div
              ref={setSlot}
              className="flex min-w-0 max-w-[calc(100vw-5rem)] items-center gap-1"
            />
            {/* The session composer's draft, or a send that couldn't go, reopens its sheet. */}
            {state.sessionId && <SpaceDraftBadge sessionId={state.sessionId} />}
          </div>,
          header.title,
        )}
      {state.render(state.selected, { shown: state.mobileOpen, fullScreen: true, toolbar: slot })}
    </>
  );
}

/** A space opened on a phone, for the session it was opened beside. */
interface OpenedMobileSpace {
  sessionId: string | null;
  key: string;
}

function isSameMobileSpace(opened: OpenedMobileSpace, target: OpenedMobileSpace | null): boolean {
  return target !== null && opened.key === target.key && opened.sessionId === target.sessionId;
}

/**
 * On a phone, the requested space over the session; "Show chat" returns to the session. Once
 * opened, the space stays mounted while the drawer is closed, so its page keeps its place. A
 * session or tab switch drops it.
 */
export function SpaceMobileDrawer({ state }: { state: SpaceRailTabState }) {
  const label = state.tabs.find((tab) => tab.key === state.selected)?.label ?? "Space";
  const target: OpenedMobileSpace | null =
    state.selected === null ? null : { sessionId: state.sessionId ?? null, key: state.selected };
  const [opened, setOpened] = useState<OpenedMobileSpace | null>(null);
  // Adjusted during render, as the panel does for its session: the kept space follows the target.
  if (opened !== null && !isSameMobileSpace(opened, target)) setOpened(null);
  else if (opened === null && target !== null && state.mobileOpen) setOpened(target);
  const kept = opened !== null && isSameMobileSpace(opened, target);
  return (
    <MobilePanelDrawer
      open={state.mobileOpen}
      title={label}
      onClose={state.closeMobile}
      testId="space-panel-drawer"
      keepMounted={kept}
      closeLabel="Show chat"
      closeIcon={MessageSquareIcon}
    >
      <SpaceMobileBody state={state} />
    </MobilePanelDrawer>
  );
}

/**
 * The start of a full screen space's bar: the sidebar button while the sidebar is closed (the
 * bar covers the header that has it), then the slot the space puts its controls into.
 */
export function SpaceFullScreenSlot({
  onToolbar,
  sidebarOpen = true,
  onOpenSidebar,
}: {
  onToolbar: (element: HTMLElement | null) => void;
  sidebarOpen?: boolean;
  onOpenSidebar?: (peek?: boolean) => void;
}) {
  return (
    <>
      {!sidebarOpen && onOpenSidebar && (
        <SidebarOpenButton onOpenSidebar={onOpenSidebar} componentId="spaces.open_sidebar" />
      )}
      {/* Inset like the space's content below it, and clear of the sidebar button. */}
      <div
        ref={onToolbar}
        data-testid="space-toolbar-slot"
        className="ml-2 flex min-w-0 flex-1 items-center gap-1"
      />
    </>
  );
}

/** The space New session starts from; it loads the space and shows it like a session's tab. */
function SpaceNewSessionPane({
  spaceId,
  view,
  onOpenSession,
  onDeleted,
}: {
  spaceId: string;
  view: SpaceTabView;
  onOpenSession?: () => void;
  onDeleted: () => void;
}) {
  const space = useSpace(spaceId, { watch: true });
  // A space that is gone or no longer readable shows its notice, not a frame, so an opening screen
  // waiting on the frame gives way (see `beginSpaceOpening`).
  const unavailable =
    space.isError && (space.data === undefined || isSpaceUnavailable(space.error));
  useEffect(() => {
    if (unavailable) endSpaceOpening(spaceId);
  }, [unavailable, spaceId]);
  if (space.isPending) return null;
  // A poll that fails for a while (the network, the server restarting) keeps the space running
  // on what was loaded; only a space that is gone or no longer readable gives way.
  if (unavailable) {
    return (
      <SpaceUnavailable
        className="m-3"
        spaceId={spaceId}
        error={space.error}
        onRetry={() => void space.refetch()}
      />
    );
  }
  return (
    <SpaceRailPane
      space={space.data}
      view={view}
      onOpenSession={view.fullScreen ? onOpenSession : undefined}
      onDeleted={onDeleted}
    />
  );
}

/** The space a New session starts from, named by `space_start` in New session's URL. */
export function useSpaceStartId(): string | null {
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  const enabled = useSpacesEnabled();
  const landing = rebasePath("/").replace(/\/$/, "");
  const atLanding = pathname.replace(/\/$/, "") === landing;
  return enabled && atLanding ? new URLSearchParams(search).get(SPACE_START_PARAM) : null;
}

const PANEL_ICON_BUTTON =
  "flex size-6 shrink-0 text-muted-foreground hover:text-foreground mobile-touch-target";

/**
 * The full screen space beside New session, staying over the session its Create session menu
 * started until that session shows the space full screen itself, so the viewer never sees the
 * session in between.
 */
interface SpaceHandoff {
  spaceId: string;
  /** The started session's ID in the URL: its temporary ID, then its real one. */
  sessionId: string;
  /** The space's frame connections and failed starts when the handoff began. */
  connections: number;
  failures: number;
}
// After this the session shows as it is, full screen or not.
const HANDOFF_TIMEOUT_MS = 15_000;
// The session's frame has connected; it gets a moment to draw before it shows.
const HANDOFF_SETTLE_MS = 150;

/**
 * The space beside New session, when New session was opened from it: docked on the right like a
 * session's side panel, or filling the screen, with the same full screen toggle. Phones show it
 * only full screen; after Open session a chip above New session brings it back.
 */
export const SpaceNewSessionPanel = memo(function SpaceNewSessionPanel({
  active,
  sidebarOpen,
  onOpenSidebar,
}: {
  /** Whether New session shows (no session is open). */
  active: boolean;
  sidebarOpen?: boolean;
  onOpenSidebar?: (peek?: boolean) => void;
}) {
  const spaceId = useSpaceStartId();
  const maximized = useSpaceRailRequest((state) => state.newSessionMaximized);
  const [toolbar, setToolbar] = useState<HTMLElement | null>(null);
  const mobile = useIsMobileViewport();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const location = useLocation();
  const rebasePath = useRebasePath();
  const replaceSearchParams = useReplaceSearchParams();
  const shown = active && spaceId !== null;

  // Create session from the full screen space's menu moves New session to the session it
  // creates, at its temporary ID first. The space stays over it until the session shows it.
  const sessionPrefix = rebasePath("/c/");
  const routeSessionId = sessionIdFromPath(location.pathname, sessionPrefix);
  const [lastFullScreen, setLastFullScreen] = useState<string | null>(null);
  const [handoff, setHandoff] = useState<SpaceHandoff | null>(null);
  const shownFullScreen = shown && maximized ? spaceId : null;
  if (shown) {
    if (lastFullScreen !== shownFullScreen) setLastFullScreen(shownFullScreen);
    if (handoff !== null) setHandoff(null);
  } else if (lastFullScreen !== null) {
    setLastFullScreen(null);
    if (routeSessionId !== null && isTempConvId(routeSessionId)) {
      const { frameConnections, failedStarts } = useSpaceRailRequest.getState();
      setHandoff({
        spaceId: lastFullScreen,
        sessionId: routeSessionId,
        connections: spaceCount(frameConnections, lastFullScreen),
        failures: spaceCount(failedStarts, lastFullScreen),
      });
    }
  } else if (handoff !== null && routeSessionId !== handoff.sessionId) {
    // The temporary ID gives way to the real one; any other page ends the handoff.
    if (isTempConvId(handoff.sessionId) && routeSessionId !== null && !isTempConvId(routeSessionId))
      setHandoff({ ...handoff, sessionId: routeSessionId });
    else setHandoff(null);
  }
  const coverSpaceId = shown ? spaceId : (handoff?.spaceId ?? null);
  const covering = !shown && handoff !== null;
  const handoffSpaceId = handoff?.spaceId ?? null;
  const handoffReady = useSpaceRailRequest(
    (state) =>
      handoff !== null &&
      state.fullScreenSpaceId === handoff.spaceId &&
      spaceCount(state.frameConnections, handoff.spaceId) > handoff.connections,
  );
  const handoffFailed = useSpaceRailRequest(
    (state) =>
      handoff !== null && spaceCount(state.failedStarts, handoff.spaceId) > handoff.failures,
  );
  useEffect(() => {
    if (handoffSpaceId === null) return undefined;
    const timer = setTimeout(
      () => {
        setHandoff(null);
      },
      handoffFailed ? 0 : handoffReady ? HANDOFF_SETTLE_MS : HANDOFF_TIMEOUT_MS,
    );
    return () => clearTimeout(timer);
  }, [handoffSpaceId, handoffReady, handoffFailed]);
  // While the cover hides the session, its new messages stay unread.
  const coveredSessionId = covering ? (handoff?.sessionId ?? null) : null;
  useEffect(() => {
    noteSpaceHandoffCover(coveredSessionId);
    return () => noteSpaceHandoffCover(null);
  }, [coveredSessionId]);
  // The space over the session is only a picture of it: the session's own space takes clicks.
  const asideRef = useRef<HTMLElement | null>(null);
  useEffect(() => {
    asideRef.current?.toggleAttribute("inert", covering);
  });

  const space = useSpace(coverSpaceId, { watch: true });
  // Full screen lasts while the space shows; the next New session starts docked unless space
  // code asks again before it opens.
  useEffect(() => {
    if (!shown) setSpaceNewSessionTabMaximized(false);
  }, [shown]);
  // The session started here shows the space as it is now; leaving New session keeps the note.
  useEffect(() => {
    if (shown && spaceId !== null) noteSpaceStartFullScreen(spaceId, maximized);
  }, [shown, spaceId, maximized]);

  // The URL names the space while it fills the screen, as on a session's page: a reload or
  // Forward opens it so again.
  const params = new URLSearchParams(location.search);
  const urlSpace = params.get(SPACE_FULL_SCREEN_PARAM);
  const handledUrlRef = useRef<string | null>(null);
  useEffect(() => {
    if (!shown || urlSpace === null || urlSpace !== spaceId) return;
    const marker = `${location.key}\n${urlSpace}`;
    if (handledUrlRef.current === marker) return;
    handledUrlRef.current = marker;
    setSpaceNewSessionTabMaximized(true);
  }, [shown, urlSpace, spaceId, location.key]);
  // A link that fills the composer without naming the space, such as a request from the space
  // before its session exists, shows the composer. Following the link rather than leaving full
  // screen before it keeps the URL write below from replacing the link with the page before it.
  const linksPrompt = params.has("prompt");
  useEffect(() => {
    if (shown && linksPrompt && urlSpace === null) setSpaceNewSessionTabMaximized(false);
  }, [shown, linksPrompt, urlSpace, location.key]);
  const setFullScreen = (next: boolean) => {
    if (spaceId !== null && !mobile) rememberSpaceFullScreen(spaceId, next);
    setSpaceNewSessionTabMaximized(next);
    if (spaceId === null || next === (urlSpace === spaceId)) return;
    const nextParams = new URLSearchParams(location.search);
    if (next) nextParams.set(SPACE_FULL_SCREEN_PARAM, spaceId);
    else nextParams.delete(SPACE_FULL_SCREEN_PARAM);
    replaceSearchParams(nextParams);
  };
  // Space code can leave full screen too (a quote sent to the composer); the URL follows.
  const fullScreenId = shown && maximized ? spaceId : null;
  const mobileRef = useRef(mobile);
  mobileRef.current = mobile;
  const wasFullScreenRef = useRef(false);
  useEffect(() => {
    const was = wasFullScreenRef.current;
    wasFullScreenRef.current = fullScreenId !== null;
    if (!was || fullScreenId !== null || !shown || urlSpace === null) return;
    if (spaceId !== null && !mobileRef.current) rememberSpaceFullScreen(spaceId, false);
    const nextParams = new URLSearchParams(location.search);
    nextParams.delete(SPACE_FULL_SCREEN_PARAM);
    replaceSearchParams(nextParams);
    // Only leaving full screen writes the URL here.
  }, [fullScreenId]); // eslint-disable-line react-hooks/exhaustive-deps

  if (coverSpaceId === null) return null;
  const panelMaximized = covering || maximized;
  const label = space.data?.name ?? "Space";
  const close = () => {
    const nextParams = new URLSearchParams(location.search);
    nextParams.delete(SPACE_START_PARAM);
    nextParams.delete(SPACE_FULL_SCREEN_PARAM);
    leaveSpaceStart(coverSpaceId, queryClient);
    replaceSearchParams(nextParams);
  };
  const onDeleted = () => {
    leaveSpaceStart(coverSpaceId, queryClient);
    // Back must not reopen New session for the deleted space.
    navigate("/space", { replace: true });
  };
  if (!panelMaximized && mobile) {
    // A phone has no room beside New session: a chip brings the space back over it.
    return (
      <div className="pointer-events-none absolute inset-x-0 top-[calc(var(--omnigent-header-height,3rem)+0.5rem)] z-30 flex justify-center px-4">
        <Button
          type="button"
          variant="outline"
          size="sm"
          componentId="spaces.new_session.show"
          className="pointer-events-auto max-w-full gap-1.5 rounded-full bg-card shadow-sm mobile-touch-target"
          onClick={() => setFullScreen(true)}
        >
          <PanelsTopLeftIcon className="size-4 shrink-0" />
          <span className="truncate">Show {label}</span>
        </Button>
      </div>
    );
  }
  return (
    <aside
      ref={asideRef}
      aria-label={label}
      aria-busy={covering || undefined}
      data-testid="space-new-session-panel"
      data-maximized={panelMaximized || undefined}
      className={cn(
        "relative z-40 min-h-0 flex-col overflow-hidden bg-card",
        // Full screen covers New session, as a full screen side panel covers its session.
        panelMaximized
          ? "absolute inset-0 flex"
          : "hidden border-l border-border md:flex md:w-[min(560px,45%)] md:shrink-0",
      )}
    >
      <div
        role="toolbar"
        aria-label={`${label} tabs`}
        className={cn(
          "flex shrink-0 items-center gap-1 border-b border-border px-2 py-3",
          // Full screen reaches the window's top-left corner while the sidebar is collapsed.
          panelMaximized && sidebarOpen === false && "traffic-light-clearance",
        )}
      >
        {panelMaximized ? (
          <SpaceFullScreenSlot
            onToolbar={setToolbar}
            sidebarOpen={sidebarOpen}
            onOpenSidebar={onOpenSidebar}
          />
        ) : (
          <div className={cn(TAB_CLASS, ACTIVE_TAB_CLASS, "min-w-0")}>
            <PanelsTopLeftIcon className="size-4 shrink-0" />
            <span className="max-w-[24ch] truncate">{label}</span>
          </div>
        )}
        <div className="ml-auto flex shrink-0 items-center gap-1 pl-1">
          {panelMaximized ? (
            // Leaving full screen shows New session, so the button shows the harness New session
            // will start, in grey until it starts, with New session's controls in a popover.
            <SpaceOpenSessionButton
              sessionId={null}
              spaceId={spaceId}
              starting={covering}
              onOpenSession={() => setFullScreen(false)}
              className={PANEL_ICON_BUTTON}
            />
          ) : (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label="Full screen"
                  className={PANEL_ICON_BUTTON}
                  onClick={() => setFullScreen(true)}
                >
                  <MaximizeIcon className="size-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">Full screen</TooltipContent>
            </Tooltip>
          )}
          {!panelMaximized && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={`Close ${label}`}
                  className={PANEL_ICON_BUTTON}
                  componentId="spaces.new_session.close"
                  onClick={close}
                >
                  <XIcon className="size-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">Close</TooltipContent>
            </Tooltip>
          )}
        </div>
      </div>
      <RenderErrorBoundary name="this space" resetKey={coverSpaceId}>
        <div className="flex min-h-0 flex-1 flex-col">
          <SpaceNewSessionPane
            key={coverSpaceId}
            spaceId={coverSpaceId}
            view={{
              shown: active,
              fullScreen: panelMaximized,
              toolbar: panelMaximized ? toolbar : null,
            }}
            onOpenSession={() => setFullScreen(false)}
            onDeleted={onDeleted}
          />
        </div>
      </RenderErrorBoundary>
    </aside>
  );
});
