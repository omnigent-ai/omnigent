/** Live canvas and input for Chrome on the session host, or on the desktop's own Mac. */

import {
  ChevronLeftIcon,
  ChevronRightIcon,
  EllipsisIcon,
  ImportIcon,
  RotateCwIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useInertRef } from "@/hooks/useInertRef";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useSessionLabel } from "@/hooks/useSessionLabel";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  type ChromeBrowserTabsReport,
  onChromeBrowserRailRequest,
  takeChromeBrowserCloses,
  takeChromeBrowserNewTabs,
} from "@/lib/chromeBrowserCommands";
import { onChromeBrowserLinkQueued, takeChromeBrowserLink } from "@/lib/chromeBrowserLinks";
import { randomUUID } from "@/lib/randomUUID";
import { readSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { openLinkOutsideChromeBrowser } from "@/lib/openLinkInApp";
import { isDatabricksWorkspace, isHostRoutingEnabled, resolveWebSocketUrl } from "@/lib/host";
import { normalizeTypedUrl } from "@/lib/normalizeTypedUrl";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";
import { getSessionHost, isHostKeyless, markHostKeyless } from "@/lib/sessionHost";
import { cn } from "@/lib/utils";
import {
  ChromeBrowserSetupCard,
  type SignInWall,
  SERVER_SETUP_NOT_SUPPORTED_TEXT,
  SETUP_NOT_SUPPORTED_TEXT,
} from "./ChromeBrowserSetupCard";
import { ChromeBrowserAddSignInsDialog, type SignInMethod } from "./ChromeBrowserAddSignInsDialog";
import { ChromeBrowserNotConfiguredHint } from "./ChromeBrowserNotConfiguredHint";
import { ChromeBrowserStartScreen } from "./ChromeBrowserStartScreen";
import {
  CopyingSignInsCard,
  CopyRefusedCard,
  CopySignInsBanner,
} from "./ChromeBrowserCopyFromChrome";
import {
  decodeFrame,
  fitPage,
  frameMatchesImage,
  isSettingUpClose,
  keyMessage,
  modifierMask,
  mouseButtonName,
  pagePoint,
  parseServerMessage,
  chromeBrowserAttachPath,
  isNewTabUrl,
  isRunnerOfflineClose,
  offlineRedialDelay,
  stopReasonForClose,
  WS_CLOSE_WRONG_REPLICA,
  type ChromeBrowserClientMessage,
  type ChromeBrowserProfile,
  type ChromeBrowserState,
  type ChromeBrowserStopReason,
} from "./chromeBrowserProtocol";
import { useDesktopHostId } from "@/lib/desktopHostId";
import {
  type ChromeBrowserSetupBackend,
  type ChromeBrowserSetupResult,
  type CopySignInsResult,
  type CopySites,
  cancelChromeBrowserSetup,
  chromeBrowserMenuOptions,
  copySignIns,
  getChromeBrowserSetup,
  previewCopySignIns,
  resetChromeBrowser,
  startChromeBrowserSetup,
} from "./chromeBrowserSetupApi";
import {
  chooseMacChrome,
  type MacChromeChoice,
  sessionBoundToThisMac,
  takeOverOnThisMac,
} from "./macChromeChoice";
import { type ChromeBrowserSocket, MacChromeLocalSocket } from "./macChromeLocalSocket";
import {
  type DeploymentSignInSetting,
  deploymentSignInSetting,
  macChromeNeedsSetup,
  macChromeSetupBackend,
} from "./macChromeSetupApi";
import {
  agentUsesThisMacChrome,
  forgetAgentUsesThisMacChrome,
  stopAgentUsesThisMacChrome,
  onAgentUsesThisMacChrome,
} from "./macChromeAgentSessions";
import {
  macChromeBridge,
  macChromeRevoked,
  macChromeUser,
  macChromeViewerBridge,
  noteMacChromeRevoked,
} from "@/lib/macChrome";
import {
  actsOnPage,
  chromeBrowserDesignTabId,
  isChromeBrowserDrawing,
  useChromeBrowserDrawing,
} from "./chromeBrowserDrawing";
import { ChromeBrowserDesignChannel } from "./chromeBrowserDesignChannel";
import { ChromeBrowserDesignTools } from "./LazyChromeBrowserDesignTools";

type Status =
  | "connecting"
  | "live"
  | "reconnecting"
  | "offline"
  | "unroutable"
  | "setting-up"
  /** The session's Chrome runs in the desktop app on a Mac this pane can't show. */
  | "mac-elsewhere"
  /** This Mac can't run Google Chrome, e.g. it isn't installed. */
  | "mac-unavailable"
  | ChromeBrowserStopReason;

/** The ⋯ menu on the session host's Chrome, through the server's setup routes. */
const HOST_SETUP_BACKEND: ChromeBrowserSetupBackend = {
  menuOptions: (sessionId) => chromeBrowserMenuOptions(sessionId),
  getSetup: (sessionId) => getChromeBrowserSetup(sessionId),
  startSetup: (sessionId, startUrl) =>
    startUrl === undefined
      ? startChromeBrowserSetup(sessionId)
      : startChromeBrowserSetup(sessionId, startUrl),
  cancelSetup: (sessionId) => cancelChromeBrowserSetup(sessionId),
  reset: (sessionId) => resetChromeBrowser(sessionId),
  previewCopy: (sessionId) => previewCopySignIns(sessionId),
  copy: (sessionId, sites) => copySignIns(sessionId, sites),
};

/** Wait this long after the pane stops resizing before asking Chrome to lay out again. */
const RESIZE_SETTLE_MS = 150;
const NOTICE_MS = 6_000;
/** Pixels per wheel "line", for mice that report lines instead of pixels. */
const WHEEL_LINE_PX = 16;
/** How often to try attaching again while the host's browser setup runs. */
const SETUP_RETRY_MS = 2_000;
/** The host may still report setup running for a moment after its tabs come back. */
const SETUP_FINISH_POLLS = 5;
const SETUP_FINISH_POLL_MS = 1_000;
/** How long a page opened from elsewhere waits for this tab, and then for a sign-in to show. */
const LINK_WAIT_MS = 10_000;
/** Drops without the setting-up close still read as setup, while the host stops or restarts Chrome. */
const SETUP_PLAIN_DROPS = 2;
/** The Mac's Chrome sends a still on attach; no picture this long after ready means it's stuck. */
const MAC_FIRST_FRAME_MS = 2_000;
/** Where the sign-in window starts for a managed work profile: Chrome's own account sign-in. */
const MANAGED_PROFILE_START_URL = "https://accounts.google.com/";

/** A setup started from this pane, waiting for its result. */
interface PendingSetup {
  /** The page to reopen if it signs the browser in. */
  returnUrl: string | null;
  /** The host's last setup completion before this one started. */
  baseline: string | null;
  /** The user's page-action count when it started; any later action keeps them where they are. */
  userActions: number;
  /** The chosen start page from the Add sign-ins dialog; absent for the host's configured setup. */
  startUrl?: string;
  /**
   * The page shown when it started, on this Mac's Chrome, whose sign-in window replaces every
   * tab: reopened however it ends, a cancel included. Null on a host, which keeps its tabs.
   */
  macPage: string | null;
  /** Cancelled from the card: nothing signed in, but the Mac's page still comes back. */
  cancelled?: boolean;
}

/** Why a setup started at a chosen start page failed, and that page, which Try again reuses. */
interface SignInFailure {
  message: string;
  startUrl: string;
}

/** A copy of cookies started from this pane: running, or how it ended. */
type CopyState =
  | { kind: "copying" }
  | { kind: "copied"; result: CopySignInsResult }
  | { kind: "refused"; result: CopySignInsResult };

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

/** The host's setup state, asked again while it still says running or the call fails. */
async function settledSetup(
  backend: ChromeBrowserSetupBackend,
  sessionId: string,
  pollsLeft: number,
): Promise<ChromeBrowserSetupResult> {
  const setup = await backend.getSetup(sessionId);
  if ((setup.status !== "running" && setup.status !== "error") || pollsLeft <= 1) return setup;
  await delay(SETUP_FINISH_POLL_MS);
  return settledSetup(backend, sessionId, pollsLeft - 1);
}

/**
 * The typed address to reopen after setup, or null when the user has since moved
 * on: only the sign-in page it bounced to may have come after it.
 */
function pageAskedFor(
  typedUrl: string | null,
  shownSinceTyped: ReadonlySet<string>,
  currentUrl: string,
): string | null {
  if (typedUrl === null) return null;
  for (const url of shownSinceTyped) if (url !== currentUrl) return null;
  return typedUrl;
}

/** Chrome reports pages in canonical form, so compare a typed address the same way. */
function canonicalUrl(url: string): string {
  try {
    return new URL(url).href;
  } catch {
    return url;
  }
}

const STATUS_TEXT: Record<Exclude<Status, "live" | "setting-up">, string> = {
  connecting: "Connecting to the Chrome browser…",
  reconnecting: "Reconnecting to the Chrome browser…",
  "not-configured": "No Chrome browser is set up on this session's host.",
  "owner-only": "Only the session owner can see this browser.",
  offline: "This session isn't running right now.",
  refused: "You don't have access to this session's Chrome browser.",
  unsupported: "This session's host needs an update to show its Chrome browser.",
  unroutable: "Can't reach this session's host from here.",
  "mac-unavailable":
    "Google Chrome isn't installed on this Mac. Install it to see this session's Chrome browser here.",
  "mac-elsewhere":
    "This session's Chrome runs in the Omnigent desktop app on your Mac. Open the desktop app there to see it.",
};

/** The card over the page while the profile can't open it; never for view-only viewers. */
function setupCardProfile(
  status: Status,
  profile: ChromeBrowserProfile,
  viewOnly: boolean,
  dismissedUrl: string | null,
  pageUrl: string,
): ChromeBrowserProfile | null {
  if (viewOnly) return null;
  if (status === "setting-up") {
    return profile.status === "setting_up" ? profile : { status: "setting_up" };
  }
  if (status !== "live" || profile.status === "ready") return null;
  if (profile.status !== "setting_up" && dismissedUrl === pageUrl) return null;
  return profile;
}

/** What a view-only pane shows instead of the page while the Chrome profile can't open it. */
function profileText(profile: ChromeBrowserProfile): string | null {
  switch (profile.status) {
    case "needs_setup":
      return "This browser needs to be signed in to open this page.";
    case "setting_up":
      return profile.message ?? "Browser setup is running on this session's host.";
    case "setup_failed":
      return profile.message ?? "Browser setup didn't finish.";
    default:
      return null;
  }
}

/** The address bar shows a blank page as empty, ready for a URL, as a new browser tab does. */
function shownAddress(url: string): string {
  return isNewTabUrl(url) ? "" : url;
}

/** Longest a focus waits for the menu that opened the tab to close. */
const MENU_CLOSE_WAIT_MS = 2_000;

/**
 * Run *focus* now, or once the menu holding focus closes: an open menu keeps focus inside it,
 * and this one lets it fall to the page on close. Focus moved anywhere else meanwhile stays.
 */
function focusAfterMenu(focus: () => void): void {
  const menu = document.activeElement?.closest('[role="menu"]');
  if (!menu) {
    focus();
    return;
  }
  // Menus portal into the body or an app root inside it, so watch the whole tree, briefly.
  const observer = new MutationObserver(() => {
    if (menu.isConnected) return;
    stop();
    if (document.activeElement === null || document.activeElement === document.body) focus();
  });
  const timer = setTimeout(() => stop(), MENU_CLOSE_WAIT_MS);
  function stop() {
    observer.disconnect();
    clearTimeout(timer);
  }
  observer.observe(document.body, { childList: true, subtree: true });
}

const TOOLBAR_BUTTON =
  "flex size-6 items-center justify-center rounded text-foreground hover:bg-muted disabled:pointer-events-none disabled:opacity-40";

export interface ChromeBrowserPaneProps {
  conversationId: string;
  /** Show the page without sending input. */
  readOnly?: boolean;
  /** Whether the pane is on screen; an inactive pane holds no connection. */
  active?: boolean;
  /** Hold user input while the host is switching to the requested tab. */
  inputBlocked?: boolean;
  className?: string;
  /** The tab the user picked in the workspace rail; null keeps whatever the host shows. */
  pickedTabId?: string | null;
  /**
   * Reports host tabs; supported hosts delegate tab controls to the rail. The pane sends queued
   * opens and persisted closes.
   */
  onTabsChange?: (report: ChromeBrowserTabsReport) => void;
  /** The rail's queued new tabs were dropped: the host can't open them. */
  onNewTabsDropped?: () => void;
  /** The rail's new tab with *requestId* went to the host. */
  onNewTabSent?: (requestId: string) => void;
  /**
   * Once the page shows, put the cursor in the address bar if the tab is new, then call
   * `onFocused`; a tab with a page open keeps focus where it is.
   */
  focusAddress?: boolean;
  onFocused?: () => void;
}

/** What one connection has told the host, and heard back, of the rail's requests. */
interface RailConnection {
  ready: boolean;
  /**
   * Whether the rail lists the host's tabs: it opens and closes them, and answers each new tab
   * by its request id. An older host gets one rail tab, and the pane's dropdown.
   */
  railTabs: boolean;
  /**
   * Whether this connection has sent the session's state. Until then the pane's state is the
   * last connection's, which may list tabs the host has since lost.
   */
  stateSeen: boolean;
  /** Whether the rail has heard this connection's first report. */
  reported: boolean;
  /** The pick sent to the host. */
  pickSent: string | null;
  closesSent: Set<string>;
}

function newRailConnection(): RailConnection {
  return {
    ready: false,
    railTabs: false,
    stateSeen: false,
    reported: false,
    pickSent: null,
    closesSent: new Set(),
  };
}

function attachUrl(conversationId: string, readOnly: boolean, keyless: boolean): string {
  // Mirrors the terminal's routing: the socket must reach the replica holding the runner tunnel.
  const hostId = isHostRoutingEnabled() ? getSessionHost(conversationId) : null;
  const unkeyed = hostId !== null && isDatabricksWorkspace() && (keyless || isHostKeyless(hostId));
  return resolveWebSocketUrl(
    chromeBrowserAttachPath(conversationId, readOnly, unkeyed ? undefined : (hostId ?? undefined)),
    { unkeyed },
  );
}

export function ChromeBrowserPane({
  conversationId,
  readOnly = false,
  active = true,
  inputBlocked = false,
  className,
  pickedTabId = null,
  onTabsChange,
  onNewTabsDropped,
  onNewTabSent,
  focusAddress = false,
  onFocused,
}: ChromeBrowserPaneProps) {
  const info = useServerInfo();
  const [status, setStatus] = useState<Status>("connecting");
  const [browser, setBrowser] = useState<ChromeBrowserState | null>(null);
  const [viewOnly, setViewOnly] = useState(readOnly);
  // Whether the host opens and closes tabs; an older one only switches between them.
  const [tabControls, setTabControls] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [profile, setProfile] = useState<ChromeBrowserProfile>({ status: "ready" });
  const [address, setAddress] = useState("");
  const [pageSize, setPageSize] = useState({ width: 0, height: 0 });
  const [stageSize, setStageSize] = useState({ width: 0, height: 0 });
  // Bumped by Retry to dial again at once.
  const [attempt, setAttempt] = useState(0);
  const [setupBusy, setSetupBusy] = useState(false);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [setupNotSupported, setSetupNotSupported] = useState(false);
  // The page whose sign-in card the user put away with "Not now".
  const [dismissedUrl, setDismissedUrl] = useState<string | null>(null);
  // A sign-in the shown page can't finish in this profile, and the page it was on.
  const [signInWall, setSignInWall] = useState<{ wall: SignInWall; url: string } | null>(null);
  // This computer's host, to tell whether the session's host's Okta Verify is this Mac's.
  const desktopHostId = useDesktopHostId();
  const desktopHostIdRef = useRef(desktopHostId);
  desktopHostIdRef.current = desktopHostId;
  const [resetConfirmOpen, setResetConfirmOpen] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);
  // Whether the host can open a sign-in window at a chosen start page, asked on each connect.
  const [signInAvailable, setSignInAvailable] = useState(false);
  const [signInOpen, setSignInOpen] = useState(false);
  // A failed setup started from the Add sign-ins dialog; without a setting the runner shows none.
  const [signInFailure, setSignInFailure] = useState<SignInFailure | null>(null);
  // Whether the host can copy sign-ins from the owner's everyday Chrome, asked with the above.
  const [copySignInsAvailable, setCopySignInsAvailable] = useState(false);
  const [copyAllSitesAvailable, setCopyAllSitesAvailable] = useState(false);
  // The "Add sign-ins…" choice picked when the dialog opens; the first offered when null.
  const [signInMethod, setSignInMethod] = useState<SignInMethod | null>(null);
  // What the dialog's copy would use, or why it can't run; null while the host is asked.
  const [copyPreview, setCopyPreview] = useState<CopySignInsResult | null>(null);
  const [copyState, setCopyState] = useState<CopyState | null>(null);
  // Whether this pane shows the desktop's Mac Chrome rather than the host's.
  const [onMacChrome, setOnMacChrome] = useState(false);
  // The session runs on another Mac, and this desktop can take it over.
  const [canTakeOver, setCanTakeOver] = useState(false);
  // The Mac's Chrome said ready but sent no picture in time.
  const [macStalled, setMacStalled] = useState(false);
  // This session's agent consent for the Mac's Chrome: allowed, declined, or not asked (null).
  const [macConsent, setMacConsent] = useState<boolean | null>(null);
  const macBridge = useMemo(() => macChromeViewerBridge(), []);
  // The host's Chrome asked to open Okta Verify. Only the machine it runs on has the user's Okta
  // Verify, so the desktop opens it when the session's host is this computer; elsewhere, or on a
  // shell that can't, the tab offers the sign-in window instead.
  const openOktaVerify = useCallback(
    async (url: string) => {
      const session = conversationId;
      const sessionHost = getSessionHost(session);
      const here = sessionHost !== null && sessionHost === desktopHostIdRef.current;
      const open = macBridge?.openOktaVerify;
      if (here && open !== undefined) {
        const { status: opened } = await open(url).catch(() => ({ status: "error" }));
        if (sessionRef.current !== session) return;
        if (opened === "opened") {
          setNotice("Opening Okta Verify on this Mac…");
          return;
        }
        if (opened === "too_soon") return;
      }
      if (sessionRef.current !== session) return;
      setSignInWall({ wall: "okta_verify_elsewhere", url: browserRef.current?.url ?? "" });
    },
    [conversationId, macBridge],
  );
  const setupBackend = useMemo<ChromeBrowserSetupBackend>(
    () => (onMacChrome && macBridge ? macChromeSetupBackend(macBridge) : HOST_SETUP_BACKEND),
    [onMacChrome, macBridge],
  );

  // Read by the socket's handlers, which must not reconnect when the transport changes.
  const setupBackendRef = useRef(setupBackend);
  setupBackendRef.current = setupBackend;
  // Which Chrome the next connection dials: the host's, or this desktop's Mac Chrome, and why.
  const transportRef = useRef<"host" | "mac">("host");
  const socketRef = useRef<ChromeBrowserSocket | null>(null);
  const addressBarRef = useRef<HTMLInputElement | null>(null);
  // As in a new browser tab, the address bar takes the first keystrokes, from empty.
  const focusEmptyAddressBar = useCallback(() => {
    setAddress("");
    addressBarRef.current?.focus();
  }, []);
  // Rail state the socket's handlers read without reconnecting when it changes.
  const pickedTabRef = useRef(pickedTabId);
  pickedTabRef.current = pickedTabId;
  const onTabsChangeRef = useRef(onTabsChange);
  onTabsChangeRef.current = onTabsChange;
  const onNewTabsDroppedRef = useRef(onNewTabsDropped);
  onNewTabsDroppedRef.current = onNewTabsDropped;
  const onNewTabSentRef = useRef(onNewTabSent);
  onNewTabSentRef.current = onNewTabSent;
  const activeRef = useRef(active);
  activeRef.current = active;
  const railRef = useRef(newRailConnection());
  // Set once the pane stops dialing for good, until the next attempt (Retry, or remounting).
  const stoppedDialingRef = useRef(false);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const addressEditingRef = useRef(false);
  const pageSizeRef = useRef(pageSize);
  const stageSizeRef = useRef(stageSize);
  const drawnSequenceRef = useRef(0);
  const pendingMoveRef = useRef<ChromeBrowserClientMessage | null>(null);
  const moveFrameRef = useRef<number | null>(null);
  const stopTrackingPressRef = useRef<(() => void) | null>(null);
  const heldKeysRef = useRef(new Map<string, KeyboardEvent>());
  // Each mouse button held down on the page, by the press that sent it.
  const heldButtonsRef = useRef(new Map<string, ChromeBrowserClientMessage>());
  const browserRef = useRef<ChromeBrowserState | null>(null);
  // A sign-in redirect leaves no trace of the page asked for, so remember what was
  // typed, and every page shown after it.
  const typedUrlRef = useRef<string | null>(null);
  const shownSinceTypedRef = useRef(new Set<string>());
  const cardRef = useRef<HTMLElement | null>(null);
  const pendingSetupRef = useRef<PendingSetup | null>(null);
  // A page to open again once a setup ends, kept until a live connection takes it; with the
  // page-action count it was kept at, so the user's own action since cancels it.
  const pendingReopenRef = useRef<{ url: string; userActions: number } | null>(null);
  // Set while the host's setup runs, so the next ready profile can finish it.
  const setupSeenRef = useRef(false);
  const setupDropsLeftRef = useRef(0);
  // Counts the user's page actions, so a late setup result doesn't take them off a page.
  const userActionsRef = useRef(0);
  // The session this pane shows now; async setup calls stop when it changes.
  const sessionRef = useRef(conversationId);
  // A page opened here from a link or another part of the app, until it has loaded.
  /** A link to open here; `requestId` names the new tab it went to, with a host that lists tabs. */
  const linkRef = useRef<{ url: string; navigated: boolean; requestId?: string } | null>(null);
  const linkTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const liveRef = useRef(false);
  // A page this tab couldn't open, offered as a link where nothing else can take it.
  const [fallbackUrl, setFallbackUrl] = useState<string | null>(null);

  /**
   * Send on the current connection; false when there is none open to take it. While a design
   * tool is open nothing that acts on the page goes, whatever asks; only `settling` (letting go
   * of keys and buttons held as it opened, or the open tool's own wheel turns) does.
   */
  const send = useCallback((message: ChromeBrowserClientMessage, settling = false): boolean => {
    if (!settling && actsOnPage(message) && isChromeBrowserDrawing(sessionRef.current)) {
      return false;
    }
    const socket = socketRef.current;
    if (socket?.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify(message));
    return true;
  }, []);

  // Annotate's questions to the host about its page; the open tool's own input goes too.
  const design = useMemo(
    () => new ChromeBrowserDesignChannel((message) => send(message, true)),
    [send],
  );

  /** Tell the rail the session's tabs, once the host has said whether it opens and closes them. */
  const reportTabs = useCallback((failed?: ChromeBrowserTabsReport["failed"]) => {
    const state = browserRef.current;
    const rail = railRef.current;
    if (!rail.ready || !rail.stateSeen || state === null) return;
    const firstOfConnection = !rail.reported;
    rail.reported = true;
    onTabsChangeRef.current?.({
      tabs: state.tabs,
      shownTabId: state.tabId,
      tabControls: rail.railTabs,
      firstOfConnection,
      requests: state.requests ?? { opened: {}, failed: [] },
      ...(failed && { failed }),
    });
  }, []);

  /**
   * Drop the rail's queued new tabs, which this host or viewer can't open. Once the pane stops
   * dialing for good, the ones already sent can't be answered either, so the rail hears of it.
   */
  const dropNewTabs = useCallback((stoppedDialing = false) => {
    if (stoppedDialing) stoppedDialingRef.current = true;
    const dropped = takeChromeBrowserNewTabs(sessionRef.current).length > 0;
    if (dropped || stoppedDialing) onNewTabsDroppedRef.current?.();
  }, []);

  /** Send what the rail asked of the host: its pick, its new tabs, then its closes. */
  const sendRailCommands = useCallback(() => {
    const state = browserRef.current;
    const rail = railRef.current;
    // Nothing connects again until the next attempt, so a request made meanwhile can't go.
    if (stoppedDialingRef.current) {
      dropNewTabs();
      return;
    }
    if (!rail.ready || !rail.stateSeen || state === null || !onTabsChangeRef.current) return;
    if (!liveRef.current || !rail.railTabs) {
      dropNewTabs();
      return;
    }
    // Draw holds a still of the page on screen: what the rail asked waits until it closes.
    if (isChromeBrowserDrawing(sessionRef.current)) return;
    const listed = (id: string) => state.tabs.some((tab) => tab.id === id);
    const picked = pickedTabRef.current;
    if (picked !== null && picked !== state.tabId && picked !== rail.pickSent && listed(picked)) {
      rail.pickSent = picked;
      send({ type: "select_tab", id: picked });
    }
    for (const { url, requestId } of takeChromeBrowserNewTabs(sessionRef.current)) {
      userActionsRef.current += 1;
      send({ type: "new_tab", ...(url !== undefined && { url }), request_id: requestId });
      onNewTabSentRef.current?.(requestId);
      if (url === undefined && activeRef.current) {
        setAddress("");
        focusAfterMenu(focusEmptyAddressBar);
      }
    }
    // Closes come straight from the rail, and from the session's state for ones a past
    // connection didn't get to send.
    const closing = new Set([
      ...takeChromeBrowserCloses(sessionRef.current),
      ...(readSessionWorkspaceState(sessionRef.current).closingChromeBrowserTabs ?? []),
    ]);
    for (const id of closing) {
      if (rail.closesSent.has(id) || !listed(id)) continue;
      rail.closesSent.add(id);
      send({ type: "close_tab", id });
    }
  }, [dropNewTabs, send, focusEmptyAddressBar]);

  const sendViewport = useCallback(() => {
    const { width, height } = stageSizeRef.current;
    if (width > 0 && height > 0) {
      send({ type: "resize", width, height, device_scale_factor: window.devicePixelRatio || 1 });
    }
  }, [send]);

  const drawFrame = useCallback(async (buffer: ArrayBuffer, source: ChromeBrowserSocket) => {
    const frame = decodeFrame(buffer);
    if (!frame) return;
    try {
      const bitmap = await createImageBitmap(new Blob([frame.jpeg], { type: "image/jpeg" }));
      const canvas = canvasRef.current;
      // Decodes finish out of order; never draw an older frame, or one from a replaced socket.
      // A picture of another shape would be stretched and put clicks in the wrong place.
      if (
        canvas &&
        socketRef.current === source &&
        frame.seq > drawnSequenceRef.current &&
        frameMatchesImage(frame, bitmap)
      ) {
        drawnSequenceRef.current = frame.seq;
        setMacStalled(false);
        if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
        if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
        canvas.getContext("2d")?.drawImage(bitmap, 0, 0);
        const current = pageSizeRef.current;
        if (current.width !== frame.width || current.height !== frame.height) {
          pageSizeRef.current = { width: frame.width, height: frame.height };
          setPageSize(pageSizeRef.current);
        }
      }
      bitmap.close();
    } catch {
      // An undecodable frame is dropped; the next one replaces it.
    } finally {
      // Acknowledged after drawing, so the runner sends no faster than this pane paints.
      if (source.readyState === WebSocket.OPEN) {
        source.send(JSON.stringify({ type: "frame_ack", seq: frame.seq }));
      }
    }
  }, []);

  useEffect(() => {
    sessionRef.current = conversationId;
    // A confirmation or reset asked for one session's host never acts on another's.
    setResetConfirmOpen(false);
    setResetBusy(false);
    setSignInAvailable(false);
    setSignInOpen(false);
    setSignInFailure(null);
    setCopySignInsAvailable(false);
    setSignInMethod(null);
    setCopyPreview(null);
    setCopyState(null);
    setSetupBusy(false);
    setSetupError(null);
    setSetupNotSupported(false);
    setDismissedUrl(null);
    setSignInWall(null);
    setOnMacChrome(false);
    setCanTakeOver(false);
    setMacStalled(false);
    setMacConsent(null);
    transportRef.current = "host";
    typedUrlRef.current = null;
    shownSinceTypedRef.current = new Set();
    pendingSetupRef.current = null;
    pendingReopenRef.current = null;
    setupSeenRef.current = false;
    setupDropsLeftRef.current = 0;
    setFallbackUrl(null);
  }, [conversationId]);

  const clearLink = useCallback(() => {
    linkRef.current = null;
    if (linkTimerRef.current !== null) clearTimeout(linkTimerRef.current);
    linkTimerRef.current = null;
  }, []);

  // This tab can't open the page: the in-app browser or system browser does, or a link offers it.
  const fallBackFromLink = useCallback(() => {
    const link = linkRef.current;
    clearLink();
    if (link === null) return;
    if (openLinkOutsideChromeBrowser(sessionRef.current, link.url)) {
      setNotice("This page couldn't open in the Chrome browser, so it opened in another browser.");
    } else {
      setFallbackUrl(link.url);
    }
  }, [clearLink]);

  const openLinkHere = useCallback(() => {
    const link = linkRef.current;
    if (link === null || link.navigated) return;
    // Draw holds a still of this page, so the link opens elsewhere rather than moving it.
    if (isChromeBrowserDrawing(sessionRef.current)) {
      fallBackFromLink();
      return;
    }
    if (!liveRef.current) return;
    // A host that lists its tabs opens it in a new tab, shown once it opens, so no tab switch
    // can hide it; an older host's tab on screen navigates. Counts as opened only once a live
    // connection took it; else the next ready opens it.
    const requestId = railRef.current.railTabs ? randomUUID() : undefined;
    const message: ChromeBrowserClientMessage =
      requestId === undefined
        ? { type: "navigate", url: link.url }
        : { type: "new_tab", url: link.url, request_id: requestId };
    if (!send(message)) return;
    link.navigated = true;
    link.requestId = requestId;
    // The user asked for this page, so a setup finishing later doesn't take them off it.
    userActionsRef.current += 1;
    // Remembered like a typed address, so a sign-in it needs reopens it after setup.
    typedUrlRef.current = link.url;
    shownSinceTypedRef.current = new Set();
    // A sign-in the page needs shows soon after; past that the page counts as opened.
    if (linkTimerRef.current !== null) clearTimeout(linkTimerRef.current);
    linkTimerRef.current = setTimeout(clearLink, LINK_WAIT_MS);
  }, [clearLink, fallBackFromLink, send]);

  useEffect(() => {
    const take = () => {
      const url = takeChromeBrowserLink(conversationId);
      if (url === null) return;
      clearLink();
      setFallbackUrl(null);
      linkRef.current = { url, navigated: false };
      // Not live in time, e.g. a host that never answers: open it elsewhere.
      linkTimerRef.current = setTimeout(fallBackFromLink, LINK_WAIT_MS);
      openLinkHere();
    };
    take();
    const unsubscribe = onChromeBrowserLinkQueued(conversationId, take);
    return () => {
      unsubscribe();
      clearLink();
    };
  }, [conversationId, clearLink, fallBackFromLink, openLinkHere]);

  const noteSetupRunning = useCallback(() => {
    setupSeenRef.current = true;
    setupDropsLeftRef.current = SETUP_PLAIN_DROPS;
  }, []);

  // Opens the page kept to reopen, once a connection takes it: a setup can end while the next
  // one is still opening. A page action of the user's since then keeps them where they are.
  const reopenPage = useCallback(() => {
    const reopen = pendingReopenRef.current;
    if (reopen === null) return;
    if (userActionsRef.current !== reopen.userActions) {
      pendingReopenRef.current = null;
      return;
    }
    if (send({ type: "navigate", url: reopen.url })) pendingReopenRef.current = null;
  }, [send]);

  // After the host's setup ends: reopen the page asked for, if it signed the browser in.
  const finishSetup = useCallback(async () => {
    // Only a setup started here has a known baseline; otherwise success can't be told.
    const pending = pendingSetupRef.current;
    if (pending === null) return;
    const session = conversationId;
    setSetupError(null);
    // Asks the host, so it holds across a server restart or host reconnect during setup.
    const setup = await settledSetup(setupBackendRef.current, session, SETUP_FINISH_POLLS);
    if (sessionRef.current !== session || pendingSetupRef.current !== pending) return;
    // No answer yet: keep it, so the next ready profile asks again.
    if (setup.status === "error" || setup.status === "running") return;
    pendingSetupRef.current = null;
    const untouched = userActionsRef.current === pending.userActions;
    if (pending.cancelled) {
      // The Mac's sign-in window took its tabs with it: the page it was on comes back.
      const page = pending.returnUrl ?? pending.macPage;
      if (pending.macPage !== null && page !== null && untouched) {
        pendingReopenRef.current = { url: page, userActions: pending.userActions };
        reopenPage();
      }
      return;
    }
    if (setup.status === "failed" && pending.startUrl !== undefined) {
      setSignInFailure({
        message: setup.error ?? "Browser setup didn't finish.",
        startUrl: pending.startUrl,
      });
      return;
    }
    const signedIn =
      setup.status === "idle" &&
      setup.setupCompletedAt !== undefined &&
      setup.setupCompletedAt !== pending.baseline;
    if (!signedIn) return;
    const page = pending.returnUrl ?? pending.macPage;
    const reopen = page !== null && untouched;
    setNotice(
      reopen ? "The browser is signed in. Opening your page again." : "The browser is signed in.",
    );
    if (reopen && page !== null) {
      pendingReopenRef.current = { url: page, userActions: pending.userActions };
      reopenPage();
    }
  }, [conversationId, reopenPage]);

  useEffect(() => {
    if (!active) return;
    let disposed = false;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let failedAttempts = 0;
    // Set once a keyed dial reached the wrong replica; the retry goes keyless, once.
    let keyless = false;
    // Whether this run asked if the session has a Mac Chrome; the answer holds until the next run.
    let macAsked = false;
    // A failed binding read warns once per run, then asks again at the offline pace.
    let bindingWarned = false;
    // Each run asks the host first, so a host that has gained a Chrome since wins, unless the
    // session's agent acts in this Mac's Chrome: the tab shows the Chrome the agent drives.
    const showsAgentsMac = () =>
      macBridge !== null && !readOnly && agentUsesThisMacChrome(conversationId);
    transportRef.current = "host";
    // Shown because the agent acts in this Mac's Chrome, not because the host has none.
    let viaAgent = false;
    // Set by a fresh look at the session's binding; each attach to this Mac's Chrome spends it,
    // so a reconnect looks again: another Mac may have taken the session meanwhile.
    let macChecked = false;
    const switchTransport = (transport: "host" | "mac") => {
      transportRef.current = transport;
      // The agent's action here was just routed by the binding.
      macChecked = transport === "mac";
      if (retryTimer !== null) clearTimeout(retryTimer);
      retryTimer = null;
      const shown = socketRef.current;
      socketRef.current = null;
      shown?.close(1000);
      setStatus("connecting");
      connect();
    };
    // The agent's first action here moves the tab off a host Chrome the agent doesn't use, and an
    // action it ran in the embedded Browser after all moves it back.
    const unsubscribeAgentMac = onAgentUsesThisMacChrome(conversationId, (usesThisMac) => {
      if (disposed) return;
      if (usesThisMac && transportRef.current === "host" && showsAgentsMac()) {
        viaAgent = true;
        switchTransport("mac");
      } else if (!usesThisMac && viaAgent && transportRef.current === "mac") {
        viaAgent = false;
        switchTransport("host");
      }
    });
    let macFrameTimer: ReturnType<typeof setTimeout> | null = null;
    const stopMacTimers = () => {
      if (macFrameTimer !== null) clearTimeout(macFrameTimer);
      macFrameTimer = null;
    };
    // On the Mac's Chrome, the deployment's pages that need a sign-in, as a host's runner says.
    let macSetting: DeploymentSignInSetting | null = null;
    let macSignedIn = false;
    let macProfileShown: ChromeBrowserProfile["status"] = "ready";

    const onProfile = (reported: ChromeBrowserProfile) => {
      setProfile(reported);
      // The page needs a sign-in this profile lacks: open it elsewhere, and keep the card.
      const blocksLink = reported.status === "needs_setup" || reported.status === "setup_failed";
      if (blocksLink && linkRef.current?.navigated) fallBackFromLink();
      // A newer setup, or a ready profile no setup of this pane waits on, supersedes
      // an earlier sign-in failure.
      if (
        reported.status === "setting_up" ||
        (reported.status === "ready" && pendingSetupRef.current === null)
      ) {
        setSignInFailure(null);
      }
      if (reported.status === "setting_up") {
        noteSetupRunning();
      } else if (setupSeenRef.current || pendingSetupRef.current !== null) {
        setupSeenRef.current = false;
        void finishSetup();
      }
    };
    // A host's runner says when the shown page needs a sign-in; for the Mac's Chrome the pane
    // matches the deployment's patterns itself.
    const showMacProfile = (url: string) => {
      if (macSetting === null) return;
      const needs = macChromeNeedsSetup(macSetting, url, macSignedIn) ? "needs_setup" : "ready";
      if (needs === macProfileShown) return;
      macProfileShown = needs;
      onProfile({ status: needs });
    };

    // A session another Mac took, or this Mac can't run, shows that instead; nothing is dialed.
    const showMacElsewhere = (
      choice: Extract<MacChromeChoice, { kind: "elsewhere" | "unavailable" }>,
    ) => {
      // Another Mac has it now: this window's record of the agent here is stale.
      forgetAgentUsesThisMacChrome(conversationId);
      if (retryTimer !== null) clearTimeout(retryTimer);
      retryTimer = null;
      fallBackFromLink();
      setCanTakeOver(choice.kind === "elsewhere" && choice.canTakeOver);
      setStatus(choice.kind === "elsewhere" ? "mac-elsewhere" : "mac-unavailable");
      dropNewTabs(true);
    };
    // The binding couldn't be read or written: never guess, ask again at a calm pace.
    const retryMacChoice = () => {
      if (!bindingWarned) console.warn("[mac-chrome] the session's binding is unavailable");
      bindingWarned = true;
      failedAttempts += 1;
      setStatus("reconnecting");
      retryTimer = setTimeout(connect, offlineRedialDelay(failedAttempts));
    };

    const connect = () => {
      if (transportRef.current === "mac" && macBridge !== null && !macChecked) {
        void chooseMacChrome({ sessionId: conversationId, bridge: macBridge, readOnly }).then(
          (choice) => {
            if (disposed || socketRef.current !== null) return;
            if (choice.kind === "mac") {
              macChecked = true;
              connect();
            } else if (choice.kind === "retry") {
              retryMacChoice();
            } else if (viaAgent) {
              // It came here following the agent, off the host's own Chrome: that one again.
              forgetAgentUsesThisMacChrome(conversationId);
              viaAgent = false;
              transportRef.current = "host";
              connect();
            } else if (choice.kind === "elsewhere" || choice.kind === "unavailable") {
              showMacElsewhere(choice);
            } else {
              // Not this Mac's to show any more: the host's Chrome, or its message, stands.
              viaAgent = false;
              transportRef.current = "host";
              connect();
            }
          },
        );
        return;
      }
      const onMac = transportRef.current !== "host" && macBridge !== null;
      if (onMac) macChecked = false;
      const socket: ChromeBrowserSocket = onMac
        ? new MacChromeLocalSocket(conversationId, macBridge, stageSizeRef.current)
        : new WebSocket(attachUrl(conversationId, readOnly, keyless));
      setOnMacChrome(onMac);
      setMacStalled(false);
      // A viewer tells only changes from no wall, so the last viewer's wall isn't this one's.
      setSignInWall(null);
      if (onMac && macBridge !== null) {
        macProfileShown = "ready";
        void Promise.all([
          deploymentSignInSetting(),
          macBridge.signInStatus(macChromeUser()).catch(() => ({})),
        ]).then(([setting, signIn]) => {
          if (disposed || socketRef.current !== socket) return;
          macSetting = setting;
          macSignedIn =
            typeof (signIn as { setup_completed_at?: unknown }).setup_completed_at === "string";
          if (browserRef.current) showMacProfile(browserRef.current.url);
        });
      }
      socket.binaryType = "arraybuffer";
      socketRef.current = socket;
      drawnSequenceRef.current = 0;
      let ready = false;
      railRef.current = newRailConnection();
      stoppedDialingRef.current = false;
      // Keep the host's setup message across the attaches made while setup runs.
      if (!setupSeenRef.current) setProfile({ status: "ready" });

      socket.addEventListener("message", (event) => {
        if (typeof event.data !== "string") {
          void drawFrame(event.data as ArrayBuffer, socket);
          return;
        }
        const message = parseServerMessage(event.data);
        if (!message) return;
        if (message.type === "ready") {
          ready = true;
          failedAttempts = 0;
          setStatus("live");
          setViewOnly(message.readOnly);
          // The rail settles new tabs only by the host's answers, so it needs a host that gives
          // them; one that opens tabs without them gets the dropdown, which only switches.
          const railTabs = message.tabControls && message.tabRequests;
          setTabControls(railTabs);
          design.connect(message.designOps);
          railRef.current.ready = true;
          railRef.current.railTabs = railTabs;
          // The profile was reset on connect; the runner may have reported it before ready.
          sendViewport();
          liveRef.current = !message.readOnly;
          if (message.readOnly) fallBackFromLink();
          else openLinkHere();
          reopenPage();
          if (onMac) {
            stopMacTimers();
            macFrameTimer = setTimeout(() => {
              if (socketRef.current === socket && drawnSequenceRef.current === 0) {
                setMacStalled(true);
              }
            }, MAC_FIRST_FRAME_MS);
          }
          // The host sends its first state before ready, so the rail hears it now; else once it
          // comes.
          reportTabs();
          sendRailCommands();
        } else if (message.type === "state") {
          browserRef.current = message.state;
          railRef.current.stateSeen = true;
          // The host couldn't open a link's new tab: the page goes elsewhere, as when it can't
          // be shown here at all.
          const linkRequest = linkRef.current?.requestId;
          if (linkRequest !== undefined && message.state.requests?.failed.includes(linkRequest)) {
            fallBackFromLink();
          }
          const shownUrl = message.state.url;
          if (
            typedUrlRef.current !== null &&
            shownUrl !== typedUrlRef.current &&
            shownUrl !== "" &&
            shownUrl !== "about:blank"
          ) {
            shownSinceTypedRef.current.add(shownUrl);
          }
          setBrowser(message.state);
          if (onMac) showMacProfile(message.state.url);
          if (!addressEditingRef.current) setAddress(shownAddress(message.state.url));
          const rail = railRef.current;
          const shownId = message.state.tabId;
          // The pick reached the host; should a new tab take its place, it is sent again.
          if (shownId !== null && shownId === rail.pickSent) rail.pickSent = null;
          reportTabs();
          sendRailCommands();
        } else if (message.type === "sign_in_wall") {
          const url = browserRef.current?.url ?? "";
          setSignInWall(message.reason === null ? null : { wall: message.reason, url });
        } else if (message.type === "okta_verify") {
          void openOktaVerify(message.url);
        } else if (message.type === "design_result") {
          design.answer(message);
        } else if (message.type === "profile") {
          onProfile(message.profile);
          // The Mac's viewer says only "ready"; the deployment's patterns still apply to the page.
          if (onMac) {
            macProfileShown = message.profile.status;
            if (browserRef.current) showMacProfile(browserRef.current.url);
          }
        } else {
          setNotice(message.message);
          const { failed } = message;
          if (failed !== undefined) {
            const rail = railRef.current;
            // The rail may ask again: for a close, once the user closes the tab again.
            if (failed.action === "close_tab" && failed.tabId) rail.closesSent.delete(failed.tabId);
            if (failed.action === "select_tab" && failed.tabId === rail.pickSent) {
              rail.pickSent = null;
            }
            reportTabs(failed);
          }
        }
      });
      socket.addEventListener("close", (event) => {
        if (disposed || socketRef.current !== socket) return;
        socketRef.current = null;
        liveRef.current = false;
        if (onMac) stopMacTimers();
        design.disconnect();
        // Not ready until the next connection says so: rail requests wait for it meanwhile.
        railRef.current.ready = false;
        if (event.code === WS_CLOSE_WRONG_REPLICA && isDatabricksWorkspace()) {
          // Keyless also reached the wrong replica: the host is unreachable from here, so stop.
          if (keyless) {
            fallBackFromLink();
            setStatus("unroutable");
            dropNewTabs(true);
            return;
          }
          keyless = true;
          const hostId = getSessionHost(conversationId);
          if (hostId) markHostKeyless(hostId);
          setStatus("reconnecting");
          connect();
          return;
        }
        const stopReason = stopReasonForClose(event.code, ready);
        // The host has no Chrome: the desktop's Mac Chrome may serve.
        if (!onMac && stopReason === "not-configured" && !macAsked) {
          macAsked = true;
          // This desktop may show its own Mac Chrome, so it waits for the answer; elsewhere the
          // pane shows the host's message, and only swaps in the card for a session on a Mac.
          const mayShowMac = macBridge !== null && !readOnly;
          const asked = chooseMacChrome({ sessionId: conversationId, bridge: macBridge, readOnly });
          if (!mayShowMac) settleClose(event, stopReason);
          void asked.then((choice) => {
            if (disposed || socketRef.current !== null) return;
            if (choice.kind === "mac") {
              transportRef.current = "mac";
              macChecked = true;
              setStatus("connecting");
              connect();
            } else if (choice.kind === "retry") {
              if (!mayShowMac) return;
              macAsked = false;
              retryMacChoice();
            } else if (choice.kind === "elsewhere" || choice.kind === "unavailable") {
              showMacElsewhere(choice);
            } else if (mayShowMac) {
              settleClose(event, stopReason);
            }
          });
          return;
        }
        // The Mac's own reason, e.g. Chrome isn't installed; the pane keeps trying.
        if (onMac && !ready && event.reason) setNotice(event.reason);
        settleClose(event, stopReason);
      });
    };

    const settleClose = (event: CloseEvent, stopReason: ChromeBrowserStopReason | null) => {
      // Setup stops the host's Chrome, which drops the stream before attaches get the
      // setting-up close. Neither is a failure: keep asking at a steady pace. Only a few
      // plain drops count, so a host that never comes back falls to the usual backoff.
      const settingUpClose = isSettingUpClose(event.code);
      const setupDrop =
        !settingUpClose &&
        stopReason === null &&
        setupSeenRef.current &&
        setupDropsLeftRef.current > 0;
      // A page waiting for this tab goes elsewhere when the tab can't be used soon.
      if (stopReason !== null || isRunnerOfflineClose(event.code) || settingUpClose) {
        fallBackFromLink();
      }
      if (settingUpClose || setupDrop) {
        if (setupDrop) setupDropsLeftRef.current -= 1;
        else noteSetupRunning();
        setStatus("setting-up");
        retryTimer = setTimeout(connect, SETUP_RETRY_MS);
        return;
      }
      if (stopReason !== null) {
        setStatus(stopReason);
        // This pane won't connect again, so nothing it waits to send will go.
        dropNewTabs(true);
        return;
      }
      failedAttempts += 1;
      // A runner reconnecting after a host restart comes back on its own, so keep dialing, slowly.
      const offline = isRunnerOfflineClose(event.code);
      setStatus(offline ? "offline" : "reconnecting");
      retryTimer = setTimeout(
        connect,
        offline ? offlineRedialDelay(failedAttempts) : nextReconnectDelay(failedAttempts),
      );
    };

    setStatus("connecting");
    if (showsAgentsMac()) {
      // The record is this window's own: the binding says whether the agent still acts here.
      void sessionBoundToThisMac(conversationId).then((here) => {
        if (disposed) return;
        if (here) {
          viaAgent = true;
          transportRef.current = "mac";
          macChecked = true;
        } else {
          forgetAgentUsesThisMacChrome(conversationId);
        }
        connect();
      });
    } else {
      connect();
    }
    return () => {
      disposed = true;
      unsubscribeAgentMac();
      stopMacTimers();
      liveRef.current = false;
      design.disconnect();
      railRef.current.ready = false;
      if (retryTimer !== null) clearTimeout(retryTimer);
      socketRef.current?.close(1000);
      socketRef.current = null;
    };
  }, [
    active,
    attempt,
    conversationId,
    readOnly,
    drawFrame,
    sendViewport,
    finishSetup,
    reopenPage,
    openOktaVerify,
    noteSetupRunning,
    fallBackFromLink,
    openLinkHere,
    reportTabs,
    sendRailCommands,
    dropNewTabs,
    design,
    macBridge,
  ]);

  // A new pick is a new request, even of a tab the host refused before.
  useEffect(() => {
    railRef.current.pickSent = null;
    sendRailCommands();
  }, [pickedTabId, sendRailCommands]);
  // The rail asked for a new tab or recorded a close: a live pane sends it now.
  useEffect(
    () => onChromeBrowserRailRequest(conversationId, sendRailCommands),
    [conversationId, sendRailCommands],
  );

  // Lay the remote page out at the size of the space it is shown in.
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    let settleTimer: ReturnType<typeof setTimeout> | null = null;
    const observer = new ResizeObserver(([entry]) => {
      const next = {
        width: Math.round(entry.contentRect.width),
        height: Math.round(entry.contentRect.height),
      };
      stageSizeRef.current = next;
      setStageSize(next);
      if (settleTimer !== null) clearTimeout(settleTimer);
      settleTimer = setTimeout(sendViewport, RESIZE_SETTLE_MS);
    });
    observer.observe(stage);
    // Moving the window to a screen of another density changes it without a resize.
    let density: MediaQueryList | null = null;
    const watchDensity = () => {
      density?.removeEventListener("change", onDensityChange);
      density = window.matchMedia?.(`(resolution: ${window.devicePixelRatio || 1}dppx)`) ?? null;
      density?.addEventListener("change", onDensityChange);
    };
    const onDensityChange = () => {
      watchDensity();
      sendViewport();
    };
    watchDensity();
    return () => {
      observer.disconnect();
      density?.removeEventListener("change", onDensityChange);
      if (settleTimer !== null) clearTimeout(settleTimer);
    };
  }, [sendViewport]);

  useEffect(() => {
    if (notice === null) return;
    const timer = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  const runnerCardProfile = setupCardProfile(
    status,
    profile,
    viewOnly,
    dismissedUrl,
    browser?.url ?? "",
  );
  // An older server has no setup routes, so it offers neither setup nor reset.
  // The Mac's sign-ins run on the desktop, so they need no setup routes on the server.
  const serverHasSetup =
    onMacChrome || (info !== "loading" && info.chrome_browser_profile_setup === true);
  const canAskSignIn = status === "live" && !viewOnly && !readOnly && serverHasSetup;
  // Asked each time the stream goes live, so a reconnected or upgraded host is asked again.
  useEffect(() => {
    if (!canAskSignIn) return;
    const session = conversationId;
    void setupBackend.menuOptions(session).then((options) => {
      // No answer (offline, timeout) keeps what's known; the next connection asks again.
      if (sessionRef.current !== session || options === null) return;
      setSignInAvailable(options.signIn);
      setCopySignInsAvailable(options.copySignIns);
      setCopyAllSitesAvailable(options.copyAllSites);
    });
  }, [canAskSignIn, conversationId, setupBackend]);

  // The shown page's sign-in can't finish in this profile: one "Sign in", until it changes.
  const shownWall =
    signInWall !== null &&
    status === "live" &&
    !viewOnly &&
    !readOnly &&
    signInWall.url === (browser?.url ?? "") &&
    dismissedUrl !== signInWall.url
      ? signInWall.wall
      : null;
  const cardProfile: ChromeBrowserProfile | null =
    (shownWall !== null ? { status: "needs_setup" } : null) ??
    runnerCardProfile ??
    (signInFailure !== null && status === "live" && !viewOnly
      ? { status: "setup_failed", message: signInFailure.message }
      : null);
  // A copy shows its own card while it runs or after it was refused.
  const copyCovers = copyState !== null && copyState.kind !== "copied";
  const shownProfile: ChromeBrowserProfile =
    status === "setting-up" && profile.status !== "setting_up" ? { status: "setting_up" } : profile;
  const profileMessage =
    viewOnly && (status === "live" || status === "setting-up") ? profileText(shownProfile) : null;
  // The live page, with no card or message over it.
  const pageVisible =
    status === "live" && cardProfile === null && !copyCovers && profileMessage === null;
  // Draw holds a still of the page, so nothing reaches the page until it closes.
  const drawing = useChromeBrowserDrawing(conversationId);
  useEffect(() => {
    if (!drawing) return;
    // Opening Draw is the user acting on this page, so a setup finishing later doesn't offer
    // to reopen another (send() wouldn't let it go).
    userActionsRef.current += 1;
  }, [drawing]);
  // Input reaches the page only while it's visible, editable and not held still by Draw.
  const interactive = pageVisible && !viewOnly && !drawing && !inputBlocked;
  const maskLivePage = inputBlocked && pageVisible;
  const controlsInertRef = useInertRef<HTMLDivElement>(maskLivePage);
  // A blank tab the user or the host opened. A page can write into a blank pop-up without
  // changing its address or title, and an older host doesn't say who opened the tab.
  const onNewTab =
    browser !== null &&
    browser.openedByPage === false &&
    isNewTabUrl(browser.url) &&
    (browser.title === "" || browser.title === "about:blank");
  // Chrome's new tab is an empty white page; the pane says what to do instead. It stays off
  // while a page loads, so a typed address shows its progress at once.
  const startScreen = pageVisible && !drawing && onNewTab && !browser?.loading;
  const onFocusedRef = useRef(onFocused);
  onFocusedRef.current = onFocused;
  useEffect(() => {
    if (!focusAddress || !active) return;
    // Wait for the page; a pane that can't show one drops the ask.
    if (status === "connecting" || status === "reconnecting" || status === "setting-up") return;
    if (status === "live" && browser === null) return;
    const focused = document.activeElement;
    const typingElsewhere =
      focused instanceof HTMLElement &&
      (focused.isContentEditable || focused.matches("input, textarea, select"));
    if (onNewTab && interactive && !typingElsewhere) focusAfterMenu(focusEmptyAddressBar);
    onFocusedRef.current?.();
  }, [focusAddress, active, status, browser, onNewTab, interactive, focusEmptyAddressBar]);
  // What the rail asked while Draw was open goes once it closes.
  useEffect(() => {
    if (!drawing) sendRailCommands();
  }, [drawing, sendRailCommands]);

  // Move focus off the hidden page onto the card, unless the user is typing elsewhere.
  const cardStatus = cardProfile?.status ?? null;
  useEffect(() => {
    if (cardStatus === null) return;
    const focused = document.activeElement;
    if (focused === null || focused === document.body || focused === canvasRef.current) {
      cardRef.current?.focus();
    }
  }, [cardStatus]);

  const pointFor = useCallback((event: { clientX: number; clientY: number }) => {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return { x: 0, y: 0 };
    return pagePoint({ x: event.clientX, y: event.clientY }, rect, pageSizeRef.current);
  }, []);

  // React registers wheel listeners as passive, which cannot stop the app from scrolling.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !interactive) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const scale = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? WHEEL_LINE_PX : 1;
      send({
        type: "mouse",
        event: "wheel",
        ...pointFor(event),
        button: "none",
        buttons: event.buttons,
        modifiers: modifierMask(event),
        delta_x: event.deltaX * scale,
        delta_y: event.deltaY * scale,
      });
    };
    canvas.addEventListener("wheel", onWheel, { passive: false });
    return () => canvas.removeEventListener("wheel", onWheel);
  }, [interactive, pointFor, send]);

  useEffect(
    () => () => {
      if (moveFrameRef.current !== null) cancelAnimationFrame(moveFrameRef.current);
    },
    [],
  );

  const flushPendingMove = () => {
    if (pendingMoveRef.current) send(pendingMoveRef.current);
    pendingMoveRef.current = null;
  };

  // Sends what the user does to the page, and notes it.
  const sendUserAction = (message: ChromeBrowserClientMessage) => {
    userActionsRef.current += 1;
    send(message);
  };

  const sendButton = (event: MouseEvent | React.MouseEvent, kind: "down" | "up") => {
    event.preventDefault();
    if (kind === "down") userActionsRef.current += 1;
    // A queued move must land before the press it led up to.
    flushPendingMove();
    const button = mouseButtonName(event.button);
    const message: ChromeBrowserClientMessage = {
      type: "mouse",
      event: kind,
      ...pointFor(event),
      button,
      buttons: event.buttons,
      modifiers: modifierMask(event),
      click_count: Math.min(Math.max(event.detail, 1), 3),
    };
    if (kind === "down") heldButtonsRef.current.set(button, message);
    else heldButtonsRef.current.delete(button);
    send(message);
  };

  const sendMove = (event: React.MouseEvent<HTMLCanvasElement>) => {
    // At most one move per painted frame; the newest position wins.
    pendingMoveRef.current = {
      type: "mouse",
      event: "move",
      ...pointFor(event),
      button: "none",
      buttons: event.buttons,
      modifiers: modifierMask(event),
    };
    if (moveFrameRef.current !== null) return;
    moveFrameRef.current = requestAnimationFrame(() => {
      moveFrameRef.current = null;
      flushPendingMove();
    });
  };

  const pressButton = (event: React.MouseEvent<HTMLCanvasElement>) => {
    event.currentTarget.focus();
    sendButton(event, "down");
    if (stopTrackingPressRef.current) return;
    // Watch the whole window, so a drag released outside the canvas still releases the page.
    const onRelease = (release: MouseEvent) => {
      sendButton(release, "up");
      if (release.buttons === 0) stopTracking();
    };
    const stopTracking = () => {
      window.removeEventListener("mouseup", onRelease);
      stopTrackingPressRef.current = null;
    };
    window.addEventListener("mouseup", onRelease);
    stopTrackingPressRef.current = stopTracking;
  };

  const sendKey = (event: React.KeyboardEvent<HTMLCanvasElement>, kind: "down" | "up") => {
    // Let the local paste shortcut through, so its paste event carries this machine's clipboard.
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "v") return;
    event.preventDefault();
    if (kind === "down") userActionsRef.current += 1;
    if (kind === "down") heldKeysRef.current.set(event.code, event.nativeEvent);
    else heldKeysRef.current.delete(event.code);
    send(keyMessage(event.nativeEvent, kind));
  };

  // Release keys still held when focus leaves, so no modifier stays stuck in Chrome.
  const releaseHeldKeys = useCallback(() => {
    for (const held of heldKeysRef.current.values()) send(keyMessage(held, "up"), true);
    heldKeysRef.current.clear();
  }, [send]);

  // When input stops (Draw, a card), buttons still held are let go now, and their later
  // release isn't sent: nothing stays pressed in Chrome, and nothing reaches it after.
  const releaseHeldButtons = useCallback(() => {
    stopTrackingPressRef.current?.();
    for (const press of heldButtonsRef.current.values()) {
      send({ ...press, event: "up", buttons: 0 } as ChromeBrowserClientMessage, true);
    }
    heldButtonsRef.current.clear();
  }, [send]);

  useEffect(() => {
    if (interactive) return;
    releaseHeldKeys();
    releaseHeldButtons();
  }, [interactive, releaseHeldKeys, releaseHeldButtons]);

  useEffect(() => () => stopTrackingPressRef.current?.(), []);

  const submitAddress = () => {
    if (!interactive) return;
    const typed = address.trim();
    if (!typed) return;
    const url = canonicalUrl(normalizeTypedUrl(typed));
    typedUrlRef.current = url;
    shownSinceTypedRef.current = new Set();
    sendUserAction({ type: "navigate", url });
  };

  /** Start setup, at *startUrl* when given; resolves true once it runs. */
  const startSetup = async (startUrl?: string): Promise<boolean> => {
    const session = conversationId;
    const returnUrl = pageAskedFor(
      typedUrlRef.current,
      shownSinceTypedRef.current,
      browserRef.current?.url ?? "",
    );
    const userActions = userActionsRef.current;
    setSetupBusy(true);
    setSetupError(null);
    // The last completion before this setup, to tell afterwards whether it signed in.
    const backend = setupBackend;
    const before = await backend.getSetup(session);
    if (sessionRef.current !== session) return false;
    if (before.status === "error") {
      setSetupBusy(false);
      setSetupError(before.error ?? "Browser setup couldn't start.");
      return false;
    }
    const result = await (startUrl === undefined
      ? backend.startSetup(session)
      : backend.startSetup(session, startUrl));
    if (sessionRef.current !== session) return false;
    setSetupBusy(false);
    if (result.status === "started" || result.status === "already_running") {
      const shownUrl = browserRef.current?.url ?? "";
      pendingSetupRef.current = {
        returnUrl,
        baseline: before.setupCompletedAt ?? null,
        userActions,
        startUrl,
        macPage: onMacChrome && shownUrl !== "" && shownUrl !== "about:blank" ? shownUrl : null,
      };
      setSignInFailure(null);
      noteSetupRunning();
      if (result.status === "started") {
        setProfile({
          status: "setting_up",
          startedBySession: session,
          ...(result.closeWhenDone ? { closeWhenDone: true } : {}),
        });
      }
      return true;
    }
    if (result.status === "not_supported" && startUrl === undefined) {
      setSetupNotSupported(true);
    } else {
      setSetupError(result.error ?? "Browser setup couldn't start.");
    }
    return false;
  };

  const signIn = async (startUrl: string) => {
    if (await startSetup(startUrl)) setSignInOpen(false);
  };

  const openAddSignIns = (method: SignInMethod | null = null) => {
    const session = conversationId;
    setSetupError(null);
    setSignInMethod(method);
    setSignInOpen(true);
    setCopyPreview(null);
    // Reads only Chrome's Local State on the host; the Keychain waits for the copy itself.
    if (copySignInsAvailable) {
      void setupBackend.previewCopy(session).then((preview) => {
        if (sessionRef.current === session) setCopyPreview(preview);
      });
    }
  };

  const copySignInsHere = async (domains: CopySites) => {
    const session = conversationId;
    setSignInOpen(false);
    setCopyState({ kind: "copying" });
    const result = await setupBackend.copy(session, domains);
    if (sessionRef.current !== session) return;
    setCopyState(result.status === "ok" ? { kind: "copied", result } : { kind: "refused", result });
  };

  const cancelSetup = async () => {
    const session = conversationId;
    setSetupBusy(true);
    setSetupError(null);
    const result = await setupBackend.cancelSetup(session);
    if (sessionRef.current !== session) return;
    setSetupBusy(false);
    if (result.status !== "ok") {
      setSetupError(result.error ?? "Browser setup couldn't be cancelled.");
      return;
    }
    const pending = pendingSetupRef.current;
    // On a host nothing more comes of it; on this Mac the page comes back once Chrome does.
    pendingSetupRef.current = pending?.macPage ? { ...pending, cancelled: true } : null;
  };

  /** This session's answer to letting its agent use the Mac's Chrome, read as the menu opens. */
  const refreshMacConsent = () => {
    const mac = macChromeBridge();
    if (!onMacChrome || mac === null) return;
    const session = conversationId;
    void mac
      .consent(session, "get")
      .then((answer) => {
        // A session stopped here is let again from the menu, as one turned down.
        if (sessionRef.current === session)
          setMacConsent(macChromeRevoked(session) ? false : answer);
      })
      .catch(() => {
        if (sessionRef.current === session) setMacConsent(null);
      });
  };

  // A revoke forgets the answer, so the agent's next action asks; "ask" asks again now.
  const changeMacConsent = async (op: "revoke" | "ask") => {
    const mac = macChromeBridge();
    if (mac === null) return;
    const session = conversationId;
    try {
      const answer = await mac.consent(session, op, op === "ask" ? { again: true } : undefined);
      if (op === "revoke") {
        // Refused at once from now on, not asked: the user lets it again from this menu.
        noteMacChromeRevoked(session, true);
        // A tab that moved here for the agent moves back to the host's Chrome.
        stopAgentUsesThisMacChrome(session);
      } else if (answer === true) {
        noteMacChromeRevoked(session, false);
      }
      if (sessionRef.current !== session) return;
      setMacConsent(op === "revoke" ? false : answer);
      if (op === "revoke") {
        setNotice("This session's agent can't use your Mac's Chrome until you let it again here.");
      } else if (answer !== true) {
        // Declined again, or asked again too soon after a "Don't Allow".
        setNotice("This session's agent still can't use your Mac's Chrome. Try again in a moment.");
      }
    } catch {
      setNotice("That didn't work. Try again.");
    }
  };

  const resetBrowser = async () => {
    const session = conversationId;
    setResetBusy(true);
    const result = await setupBackend.reset(session);
    if (sessionRef.current !== session) return;
    setResetBusy(false);
    setResetConfirmOpen(false);
    if (result.status === "ok") {
      setDismissedUrl(null);
      setSignInFailure(null);
      typedUrlRef.current = null;
      pendingSetupRef.current = null;
      pendingReopenRef.current = null;
      setNotice("The browser was signed out and its profile deleted.");
    } else if (result.status === "not_supported") {
      setNotice(SETUP_NOT_SUPPORTED_TEXT);
    } else {
      setNotice(result.error ?? "The browser couldn't be reset.");
    }
  };

  const drawn = fitPage(pageSize, stageSize);
  let setupUnsupportedText: string | null = null;
  if (!serverHasSetup) setupUnsupportedText = SERVER_SETUP_NOT_SUPPORTED_TEXT;
  else if (setupNotSupported) setupUnsupportedText = SETUP_NOT_SUPPORTED_TEXT;
  const tabs = browser?.tabs ?? [];
  const startedBy = cardProfile?.startedBySession ?? null;
  const startedHere = startedBy === conversationId;
  const startedByLabel = useSessionLabel(startedHere ? null : startedBy, conversationId);

  return (
    <div
      className={cn("flex min-h-0 min-w-0 flex-col", className)}
      data-chrome-browser-pane={conversationId}
    >
      <div
        ref={controlsInertRef}
        data-chrome-controls=""
        aria-hidden={maskLivePage || undefined}
        className={cn(
          "flex shrink-0 items-center gap-1 border-border border-b bg-card px-2 py-1.5",
          maskLivePage && "invisible",
        )}
      >
        <button
          type="button"
          onClick={() => sendUserAction({ type: "back" })}
          disabled={!interactive || !browser?.canGoBack}
          aria-label="Go back"
          className={TOOLBAR_BUTTON}
        >
          <ChevronLeftIcon className="size-4" />
        </button>
        <button
          type="button"
          onClick={() => sendUserAction({ type: "forward" })}
          disabled={!interactive || !browser?.canGoForward}
          aria-label="Go forward"
          className={TOOLBAR_BUTTON}
        >
          <ChevronRightIcon className="size-4" />
        </button>
        <button
          type="button"
          onClick={() => sendUserAction({ type: "reload" })}
          disabled={!interactive}
          aria-label="Reload"
          className={TOOLBAR_BUTTON}
        >
          <RotateCwIcon className={cn("size-4", browser?.loading && "animate-spin")} />
        </button>
        <input
          ref={addressBarRef}
          type="text"
          value={address}
          spellCheck={false}
          autoCorrect="off"
          autoCapitalize="off"
          placeholder="Enter a URL"
          aria-label="Address bar"
          readOnly={!interactive}
          onChange={(event) => setAddress(event.target.value)}
          onFocus={() => {
            addressEditingRef.current = true;
          }}
          onBlur={() => {
            addressEditingRef.current = false;
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              submitAddress();
              event.currentTarget.blur();
            }
          }}
          className="h-6 min-w-0 flex-1 rounded-md border border-input bg-transparent px-2 text-foreground text-sm outline-none placeholder:text-muted-foreground focus-visible:border-ring dark:bg-input"
        />
        {tabs.length > 1 && !(tabControls && onTabsChange) && (
          <Select
            value={browser?.tabId ?? undefined}
            onValueChange={(id) => sendUserAction({ type: "select_tab", id })}
            disabled={!interactive}
          >
            <SelectTrigger size="sm" aria-label="Browser tab" className="h-6 max-w-40 text-xs">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {tabs.map((tab) => (
                <SelectItem key={tab.id} value={tab.id}>
                  {tab.title || tab.url || "Untitled"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <ChromeBrowserDesignTools
          tabId={chromeBrowserDesignTabId(conversationId)}
          url={browser?.url ?? ""}
          page={`${browser?.tabId ?? ""} ${browser?.url ?? ""}`}
          frame={canvasRef}
          stage={stageRef}
          pageSize={pageSize}
          design={viewOnly ? null : design}
          usable={pageVisible && pageSize.width > 0}
          active={active}
        />
        {status === "live" && viewOnly && (
          <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-muted-foreground text-xs">
            View only
          </span>
        )}
        {onMacChrome && (status === "live" || status === "setting-up") && (
          <span
            title="This tab shows Omnigent's own Chrome on this Mac"
            className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-muted-foreground text-xs"
          >
            This Mac
          </span>
        )}
        {canAskSignIn && copySignInsAvailable && (
          <Button
            variant="outline"
            size="sm"
            title="Import from Chrome — bring your sign-ins over"
            onClick={() => openAddSignIns("copy")}
            disabled={copyState?.kind === "copying"}
            className="shrink-0"
          >
            <ImportIcon aria-hidden data-icon="inline-start" />
            Import
          </Button>
        )}
        {!readOnly &&
          !viewOnly &&
          serverHasSetup &&
          (status === "live" || status === "setting-up") && (
            <DropdownMenu onOpenChange={(open) => open && refreshMacConsent()}>
              <DropdownMenuTrigger asChild>
                <button type="button" aria-label="Browser menu" className={TOOLBAR_BUTTON}>
                  <EllipsisIcon className="size-4" />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {(signInAvailable || copySignInsAvailable) && status === "live" && (
                  <DropdownMenuItem
                    onSelect={() => openAddSignIns()}
                    disabled={copyState?.kind === "copying"}
                  >
                    Add sign-ins…
                  </DropdownMenuItem>
                )}
                {onMacChrome && macConsent === true && (
                  <DropdownMenuItem onSelect={() => void changeMacConsent("revoke")}>
                    Stop this session&apos;s agent using this Chrome
                  </DropdownMenuItem>
                )}
                {onMacChrome && macConsent === false && (
                  <DropdownMenuItem onSelect={() => void changeMacConsent("ask")}>
                    Let this session&apos;s agent use this Chrome…
                  </DropdownMenuItem>
                )}
                <DropdownMenuItem
                  variant="destructive"
                  onSelect={() => setResetConfirmOpen(true)}
                  disabled={copyState?.kind === "copying"}
                >
                  Reset browser…
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          )}
      </div>
      <ChromeBrowserAddSignInsDialog
        open={signInOpen && !viewOnly && status === "live"}
        onOpenChange={(open) => {
          setSignInOpen(open);
          if (!open) setSetupError(null);
        }}
        currentUrl={browser?.url ?? ""}
        busy={setupBusy}
        error={setupError}
        windowAvailable={signInAvailable}
        copyAvailable={copySignInsAvailable}
        allSitesAvailable={copyAllSitesAvailable}
        initialMethod={signInMethod ?? undefined}
        copyPreview={copyPreview}
        place={onMacChrome ? "mac" : "host"}
        onOpenWindow={(startUrl) => void signIn(startUrl)}
        onCopy={(domains) => void copySignInsHere(domains)}
      />
      <Dialog
        open={resetConfirmOpen && !viewOnly}
        onOpenChange={(open) => !resetBusy && setResetConfirmOpen(open)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Sign this browser out and delete its profile?</DialogTitle>
            <DialogDescription>
              {onMacChrome
                ? "Every session using your Mac's Chrome loses its sign-ins, and its open pages close."
                : "Every session on this host loses the signed-in browser, and its open pages close."}{" "}
              You can set it up again later.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setResetConfirmOpen(false)}
              disabled={resetBusy}
            >
              Cancel
            </Button>
            <Button variant="destructive" onClick={() => void resetBrowser()} disabled={resetBusy}>
              Reset browser
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {fallbackUrl !== null && (
        <p role="status" className="shrink-0 border-border border-b px-2 py-1 text-xs">
          This page couldn&apos;t open in the Chrome browser.{" "}
          <a
            href={fallbackUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="underline"
            onClick={() => setFallbackUrl(null)}
          >
            Open it in a new tab
          </a>
        </p>
      )}
      {notice !== null && (
        <p role="status" className="shrink-0 border-border border-b px-2 py-1 text-xs">
          {notice}
        </p>
      )}
      {copyState?.kind === "copied" && (
        <CopySignInsBanner result={copyState.result} onDismiss={() => setCopyState(null)} />
      )}
      <div
        ref={stageRef}
        className="relative flex min-h-0 min-w-0 flex-1 items-center justify-center overflow-hidden bg-muted"
      >
        <canvas
          ref={canvasRef}
          tabIndex={interactive ? 0 : -1}
          role={interactive ? "application" : "img"}
          aria-label={browser?.title ? `Chrome browser: ${browser.title}` : "Chrome browser"}
          style={{ width: drawn.width, height: drawn.height }}
          className={cn(
            "outline-none",
            status !== "live" && "opacity-40",
            inputBlocked && "invisible",
          )}
          onMouseDown={interactive ? pressButton : undefined}
          onMouseMove={interactive ? sendMove : undefined}
          onContextMenu={interactive ? (event) => event.preventDefault() : undefined}
          onKeyDown={interactive ? (event) => sendKey(event, "down") : undefined}
          onKeyUp={interactive ? (event) => sendKey(event, "up") : undefined}
          onBlur={releaseHeldKeys}
          onPaste={
            interactive
              ? (event) => {
                  event.preventDefault();
                  const text = event.clipboardData.getData("text");
                  if (text) send({ type: "text", text });
                }
              : undefined
          }
        />
        {startScreen && !inputBlocked && <ChromeBrowserStartScreen viewOnly={viewOnly} />}
        {macStalled && status === "live" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-muted px-6 text-center text-muted-foreground text-sm">
            <p role="status">Waiting for your Mac&apos;s Chrome to show the page…</p>
            <button
              type="button"
              onClick={() => setAttempt((count) => count + 1)}
              className="rounded-md border border-input px-2 py-1 text-foreground text-xs hover:bg-card"
            >
              Retry
            </button>
          </div>
        )}
        {profileMessage !== null && (
          <div className="absolute inset-0 flex items-center justify-center bg-muted px-6 text-center text-muted-foreground text-sm">
            <p role="status">{profileMessage}</p>
          </div>
        )}
        {copyState?.kind === "copying" && !viewOnly && <CopyingSignInsCard />}
        {copyState?.kind === "refused" && !viewOnly && (
          <CopyRefusedCard
            result={copyState.result}
            onDone={() => setCopyState(null)}
            onUseWindow={
              signInAvailable
                ? () => {
                    setCopyState(null);
                    openAddSignIns("window");
                  }
                : undefined
            }
          />
        )}
        {cardProfile !== null && !copyCovers && (
          <ChromeBrowserSetupCard
            profile={cardProfile}
            place={onMacChrome ? "mac" : "host"}
            wall={shownWall}
            startedHere={startedHere}
            startedByTitle={startedByLabel?.title ?? null}
            busy={setupBusy}
            unsupportedText={setupUnsupportedText}
            error={setupError}
            onStart={() =>
              // A wall signs the profile in to the work account; a failure of this pane's
              // chosen-page setup retries at that page.
              void startSetup(
                shownWall !== null
                  ? MANAGED_PROFILE_START_URL
                  : cardProfile.status === "setup_failed"
                    ? signInFailure?.startUrl
                    : undefined,
              )
            }
            onDismiss={() => {
              setDismissedUrl(browser?.url ?? "");
              setSignInFailure(null);
            }}
            onCancel={() => void cancelSetup()}
            focusRef={cardRef}
          />
        )}
        {status !== "live" && status !== "setting-up" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 px-6 text-center text-muted-foreground text-sm">
            <p role="status">{STATUS_TEXT[status]}</p>
            {status === "not-configured" && !viewOnly && (
              <ChromeBrowserNotConfiguredHint
                sessionId={conversationId}
                onRetry={() => setAttempt((count) => count + 1)}
              />
            )}
            {status === "mac-elsewhere" && canTakeOver && macBridge !== null && (
              <button
                type="button"
                onClick={() => {
                  const session = conversationId;
                  void takeOverOnThisMac(session).then((moved) => {
                    if (sessionRef.current !== session) return;
                    if (!moved) {
                      setNotice("This session couldn't move to this Mac. Try again.");
                      return;
                    }
                    setCanTakeOver(false);
                    setAttempt((count) => count + 1);
                  });
                }}
                className="rounded-md border border-input px-2 py-1 text-foreground text-xs hover:bg-card"
              >
                Use this Mac&apos;s Chrome instead
              </button>
            )}
            {status === "offline" && (
              <button
                type="button"
                onClick={() => setAttempt((count) => count + 1)}
                className="rounded-md border border-input px-2 py-1 text-foreground text-xs hover:bg-card"
              >
                Retry
              </button>
            )}
          </div>
        )}
        {maskLivePage && (
          <div
            role="status"
            className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-card text-muted-foreground"
          >
            <Spinner />
            <span>Opening Chrome tab…</span>
          </div>
        )}
      </div>
    </div>
  );
}
