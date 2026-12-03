/** Live canvas and input for Chrome on the session host. */

import { ChevronLeftIcon, ChevronRightIcon, EllipsisIcon, RotateCwIcon } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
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
import { isDatabricksWorkspace, isHostRoutingEnabled, resolveWebSocketUrl } from "@/lib/host";
import { normalizeTypedUrl } from "@/lib/normalizeTypedUrl";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";
import { getSessionHost, isHostKeyless, markHostKeyless } from "@/lib/sessionHost";
import { cn } from "@/lib/utils";
import { ChromeBrowserSetupCard, SETUP_NOT_SUPPORTED_TEXT } from "./ChromeBrowserSetupCard";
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
  isRunnerOfflineClose,
  offlineRedialDelay,
  stopReasonForClose,
  WS_CLOSE_WRONG_REPLICA,
  type ChromeBrowserClientMessage,
  type ChromeBrowserProfile,
  type ChromeBrowserState,
  type ChromeBrowserStopReason,
} from "./chromeBrowserProtocol";
import {
  type ChromeBrowserSetupResult,
  cancelChromeBrowserSetup,
  getChromeBrowserSetup,
  resetChromeBrowser,
  startChromeBrowserSetup,
} from "./chromeBrowserSetupApi";

type Status =
  | "connecting"
  | "live"
  | "reconnecting"
  | "offline"
  | "unroutable"
  | "setting-up"
  | ChromeBrowserStopReason;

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

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

/** The host's setup state, asked again while it still says running. */
async function settledSetup(
  sessionId: string,
  pollsLeft: number,
): Promise<ChromeBrowserSetupResult> {
  const setup = await getChromeBrowserSetup(sessionId);
  if (setup.status !== "running" || pollsLeft <= 1) return setup;
  await delay(SETUP_FINISH_POLL_MS);
  return settledSetup(sessionId, pollsLeft - 1);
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

const STATUS_TEXT: Record<Exclude<Status, "live" | "setting-up">, string> = {
  connecting: "Connecting to the Chrome browser…",
  reconnecting: "Reconnecting to the Chrome browser…",
  "not-configured": "No Chrome browser is set up on this session's host.",
  "owner-only": "Only the session owner can see this browser.",
  offline: "This session isn't running right now.",
  refused: "You don't have access to this session's Chrome browser.",
  unsupported: "This session's host needs an update to show its Chrome browser.",
  unroutable: "Can't reach this session's host from here.",
};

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

const TOOLBAR_BUTTON =
  "flex size-6 items-center justify-center rounded text-foreground hover:bg-muted disabled:pointer-events-none disabled:opacity-40";

export interface ChromeBrowserPaneProps {
  conversationId: string;
  /** Show the page without sending input. */
  readOnly?: boolean;
  /** Whether the pane is on screen; an inactive pane holds no connection. */
  active?: boolean;
  className?: string;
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
  className,
}: ChromeBrowserPaneProps) {
  const [status, setStatus] = useState<Status>("connecting");
  const [browser, setBrowser] = useState<ChromeBrowserState | null>(null);
  const [viewOnly, setViewOnly] = useState(readOnly);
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
  const [resetConfirmOpen, setResetConfirmOpen] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);

  const socketRef = useRef<WebSocket | null>(null);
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
  const browserRef = useRef<ChromeBrowserState | null>(null);
  // A sign-in redirect leaves no trace of the page asked for, so remember what was
  // typed, and every page shown after it.
  const typedUrlRef = useRef<string | null>(null);
  const shownSinceTypedRef = useRef(new Set<string>());
  // The host's last setup completion before this pane started one; undefined when unknown.
  const setupBaselineRef = useRef<string | null | undefined>(undefined);
  const cardRef = useRef<HTMLElement | null>(null);
  // The page to reopen once a setup started here succeeds.
  const returnUrlRef = useRef<string | null>(null);
  // Set while the host's setup runs, so the next ready profile can finish it.
  const setupSeenRef = useRef(false);

  const send = useCallback((message: ChromeBrowserClientMessage) => {
    const socket = socketRef.current;
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
  }, []);

  const sendViewport = useCallback(() => {
    const { width, height } = stageSizeRef.current;
    if (width > 0 && height > 0) send({ type: "resize", width, height });
  }, [send]);

  const drawFrame = useCallback(async (buffer: ArrayBuffer, source: WebSocket) => {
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
    setSetupError(null);
    setSetupNotSupported(false);
    setDismissedUrl(null);
    typedUrlRef.current = null;
    shownSinceTypedRef.current = new Set();
    returnUrlRef.current = null;
    setupBaselineRef.current = undefined;
    setupSeenRef.current = false;
  }, [conversationId]);

  // After the host's setup ends: reopen the page asked for, if it signed the browser in.
  const finishSetup = useCallback(async () => {
    const returnUrl = returnUrlRef.current;
    const baseline = setupBaselineRef.current;
    returnUrlRef.current = null;
    setupBaselineRef.current = undefined;
    setSetupError(null);
    // Asks the host, so it holds across a server restart or host reconnect during setup.
    const setup = await settledSetup(conversationId, SETUP_FINISH_POLLS);
    const signedIn =
      setup.status === "idle" &&
      setup.setupCompletedAt !== undefined &&
      setup.setupCompletedAt !== baseline;
    if (!signedIn) return;
    setNotice(
      returnUrl
        ? "The browser is signed in. Opening your page again."
        : "The browser is signed in.",
    );
    if (returnUrl) send({ type: "navigate", url: returnUrl });
  }, [conversationId, send]);

  useEffect(() => {
    if (!active) return;
    let disposed = false;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let failedAttempts = 0;
    // Set once a keyed dial reached the wrong replica; the retry goes keyless, once.
    let keyless = false;

    const connect = () => {
      const socket = new WebSocket(attachUrl(conversationId, readOnly, keyless));
      socket.binaryType = "arraybuffer";
      socketRef.current = socket;
      drawnSequenceRef.current = 0;
      let ready = false;
      setProfile({ status: "ready" });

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
          setProfile({ status: "ready" });
          sendViewport();
        } else if (message.type === "state") {
          browserRef.current = message.state;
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
          if (!addressEditingRef.current) setAddress(message.state.url);
        } else if (message.type === "profile") {
          setProfile(message.profile);
          if (message.profile.status === "setting_up") {
            setupSeenRef.current = true;
          } else if (setupSeenRef.current) {
            setupSeenRef.current = false;
            void finishSetup();
          }
        } else {
          setNotice(message.message);
        }
      });
      socket.addEventListener("close", (event) => {
        if (disposed || socketRef.current !== socket) return;
        socketRef.current = null;
        if (event.code === WS_CLOSE_WRONG_REPLICA && isDatabricksWorkspace()) {
          // Keyless also reached the wrong replica: the host is unreachable from here, so stop.
          if (keyless) {
            setStatus("unroutable");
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
        // Setup stops the host's Chrome, which drops the stream before attaches get the
        // setting-up close. Neither is a failure: keep asking at a steady pace.
        if (isSettingUpClose(event.code) || (setupSeenRef.current && stopReason === null)) {
          setupSeenRef.current = true;
          setStatus("setting-up");
          retryTimer = setTimeout(connect, SETUP_RETRY_MS);
          return;
        }
        if (stopReason !== null) {
          setStatus(stopReason);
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
      });
    };

    setStatus("connecting");
    connect();
    return () => {
      disposed = true;
      if (retryTimer !== null) clearTimeout(retryTimer);
      socketRef.current?.close(1000);
      socketRef.current = null;
    };
  }, [active, attempt, conversationId, readOnly, drawFrame, sendViewport, finishSetup]);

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
    return () => {
      observer.disconnect();
      if (settleTimer !== null) clearTimeout(settleTimer);
    };
  }, [sendViewport]);

  useEffect(() => {
    if (notice === null) return;
    const timer = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  // The card over the page while the profile can't open it; not for view-only viewers.
  const cardProfile: ChromeBrowserProfile | null =
    status === "setting-up"
      ? profile.status === "setting_up"
        ? profile
        : { status: "setting_up" }
      : status === "live" &&
          !viewOnly &&
          profile.status !== "ready" &&
          (profile.status === "setting_up" || dismissedUrl !== (browser?.url ?? ""))
        ? profile
        : null;
  // The card hides the page, so input must not reach it.
  const interactive = status === "live" && !viewOnly && cardProfile === null;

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

  const sendButton = (event: MouseEvent | React.MouseEvent, kind: "down" | "up") => {
    event.preventDefault();
    // A queued move must land before the press it led up to.
    flushPendingMove();
    send({
      type: "mouse",
      event: kind,
      ...pointFor(event),
      button: mouseButtonName(event.button),
      buttons: event.buttons,
      modifiers: modifierMask(event),
      click_count: Math.min(Math.max(event.detail, 1), 3),
    });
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
    if (kind === "down") heldKeysRef.current.set(event.code, event.nativeEvent);
    else heldKeysRef.current.delete(event.code);
    send(keyMessage(event.nativeEvent, kind));
  };

  // Release keys still held when focus leaves, so no modifier stays stuck in Chrome.
  const releaseHeldKeys = useCallback(() => {
    for (const held of heldKeysRef.current.values()) send(keyMessage(held, "up"));
    heldKeysRef.current.clear();
  }, [send]);

  useEffect(() => {
    if (!interactive) releaseHeldKeys();
  }, [interactive, releaseHeldKeys]);

  useEffect(() => () => stopTrackingPressRef.current?.(), []);

  const submitAddress = () => {
    if (!interactive) return;
    const typed = address.trim();
    if (!typed) return;
    const url = normalizeTypedUrl(typed);
    typedUrlRef.current = url;
    shownSinceTypedRef.current = new Set();
    send({ type: "navigate", url });
  };

  const startSetup = async () => {
    returnUrlRef.current = pageAskedFor(
      typedUrlRef.current,
      shownSinceTypedRef.current,
      browserRef.current?.url ?? "",
    );
    setSetupBusy(true);
    setSetupError(null);
    const before = await getChromeBrowserSetup(conversationId);
    setupBaselineRef.current =
      before.status === "error" ? undefined : (before.setupCompletedAt ?? null);
    const result = await startChromeBrowserSetup(conversationId);
    setSetupBusy(false);
    if (result.status === "started") {
      setupSeenRef.current = true;
      setProfile({ status: "setting_up", startedBySession: conversationId });
    } else if (result.status === "already_running") {
      setupSeenRef.current = true;
    } else if (result.status === "not_supported") {
      setSetupNotSupported(true);
    } else {
      setSetupError(result.error ?? "Browser setup couldn't start.");
    }
  };

  const cancelSetup = async () => {
    setSetupBusy(true);
    setSetupError(null);
    const result = await cancelChromeBrowserSetup(conversationId);
    setSetupBusy(false);
    if (result.status === "ok") returnUrlRef.current = null;
    else setSetupError(result.error ?? "Browser setup couldn't be cancelled.");
  };

  const resetBrowser = async () => {
    setResetBusy(true);
    const result = await resetChromeBrowser(conversationId);
    setResetBusy(false);
    setResetConfirmOpen(false);
    if (result.status === "ok") {
      setDismissedUrl(null);
      typedUrlRef.current = null;
      returnUrlRef.current = null;
      setNotice("The browser was signed out and its profile deleted.");
    } else if (result.status === "not_supported") {
      setNotice(SETUP_NOT_SUPPORTED_TEXT);
    } else {
      setNotice(result.error ?? "The browser couldn't be reset.");
    }
  };

  const drawn = fitPage(pageSize, stageSize);
  const profileMessage = status === "live" && viewOnly ? profileText(profile) : null;
  const tabs = browser?.tabs ?? [];
  const startedBy = cardProfile?.startedBySession ?? null;
  const startedHere = startedBy === conversationId;
  const startedByLabel = useSessionLabel(startedHere ? null : startedBy, conversationId);

  return (
    <div
      className={cn("flex min-h-0 min-w-0 flex-col", className)}
      data-chrome-browser-pane={conversationId}
    >
      <div className="flex shrink-0 items-center gap-1 border-border border-b bg-card px-2 py-1.5">
        <button
          type="button"
          onClick={() => send({ type: "back" })}
          disabled={!interactive || !browser?.canGoBack}
          aria-label="Go back"
          className={TOOLBAR_BUTTON}
        >
          <ChevronLeftIcon className="size-4" />
        </button>
        <button
          type="button"
          onClick={() => send({ type: "forward" })}
          disabled={!interactive || !browser?.canGoForward}
          aria-label="Go forward"
          className={TOOLBAR_BUTTON}
        >
          <ChevronRightIcon className="size-4" />
        </button>
        <button
          type="button"
          onClick={() => send({ type: "reload" })}
          disabled={!interactive}
          aria-label="Reload"
          className={TOOLBAR_BUTTON}
        >
          <RotateCwIcon className={cn("size-4", browser?.loading && "animate-spin")} />
        </button>
        <input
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
        {tabs.length > 1 && (
          <Select
            value={browser?.tabId ?? undefined}
            onValueChange={(id) => send({ type: "select_tab", id })}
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
        {status === "live" && viewOnly && (
          <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-muted-foreground text-xs">
            View only
          </span>
        )}
        {!readOnly && (status === "live" || status === "setting-up") && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <button type="button" aria-label="Browser menu" className={TOOLBAR_BUTTON}>
                <EllipsisIcon className="size-4" />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem variant="destructive" onSelect={() => setResetConfirmOpen(true)}>
                Reset browser…
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      <Dialog
        open={resetConfirmOpen}
        onOpenChange={(open) => !resetBusy && setResetConfirmOpen(open)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Sign this browser out and delete its profile?</DialogTitle>
            <DialogDescription>
              Every session on this host loses the signed-in browser, and its open pages close. You
              can set it up again later.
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
      {notice !== null && (
        <p role="status" className="shrink-0 border-border border-b px-2 py-1 text-xs">
          {notice}
        </p>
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
          className={cn("outline-none", status !== "live" && "opacity-40")}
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
        {profileMessage !== null && (
          <div className="absolute inset-0 flex items-center justify-center bg-muted px-6 text-center text-muted-foreground text-sm">
            <p role="status">{profileMessage}</p>
          </div>
        )}
        {cardProfile !== null && (
          <ChromeBrowserSetupCard
            profile={cardProfile}
            startedHere={startedHere}
            startedByTitle={startedByLabel?.title ?? null}
            busy={setupBusy}
            notSupported={setupNotSupported}
            error={setupError}
            onStart={() => void startSetup()}
            onDismiss={() => setDismissedUrl(browser?.url ?? "")}
            onCancel={() => void cancelSetup()}
            focusRef={cardRef}
          />
        )}
        {status !== "live" && status !== "setting-up" && (
          <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 px-6 text-center text-muted-foreground text-sm">
            <p role="status">{STATUS_TEXT[status]}</p>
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
      </div>
    </div>
  );
}
