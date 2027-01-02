import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";

import { SelectionPopupActions } from "@/components/chat/SelectionPopup";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { XIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { usePendingApprovalItems } from "@/components/approvals/pendingApprovals";
import { useAutomationsEnabled, type Conversation } from "@/hooks/useConversations";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { cn } from "@/lib/utils";
import { withBasePath } from "@/lib/basePath";
import { getOmnigentSpaceFrame, getThemeRoots } from "@/lib/host";
import { UI_FONT_SIZE_MOBILE_QUERY } from "@/lib/uiFontPreferences";
import { collectInboxItems, type InboxItem } from "@/lib/inbox";
import { randomUUID } from "@/lib/randomUUID";
import { useNavigate, useRebasePath } from "@/lib/routing";
import {
  noteSpaceFrameConnected,
  noteSpaceFrameTimedOut,
  requestSpaceCreateSessionMenu,
  type SpacePromptReview,
  spaceFillsScreen,
} from "@/lib/spaceRailTabs";

import type {
  SpaceActionRequest,
  SpaceBridge,
  SpacePageRequest,
  SpacePendingInputShowRequest,
  SpaceSelection,
} from "./spaceBridge";
import { BridgeError, SELECTION_TEXT_LIMIT, startSpaceBridge } from "./spaceBridge";
import { subscribeSpacePush, type SpacePushSubscription } from "./spacePushSocket";
import { ApiError } from "@/lib/sessionsApi";
import { createSpaceTicketReader, lookupTicketProjectName } from "./spaceTickets";
import { SPACE_CACHED_READS_MAX_BYTES, spaceWatchCache } from "./spaceWatchCache";
import {
  composeSpaceContextPrompt,
  spaceBoardNewSessionUrl,
  spaceNewSessionUrl,
  spaceSessionUrl,
} from "./spacePages";
import { type PreviewRecords, createPreviewRpc } from "./previewRpc";
import {
  type SpaceConsentKind,
  type SpaceConsentScope,
  isSpaceConsentRemembered,
  rememberSpaceConsent,
} from "./spaceConsentStore";
import {
  pendingInputTargets,
  retainedItemsBySession,
  spacePendingInputItems,
  type PendingInputTarget,
  pendingInputSessionTitle,
} from "./spacePendingInput";
import {
  SPACE_PENDING_INPUT_ARM_DELAY_MS,
  SpacePendingInputPopover,
} from "./SpacePendingInputPopover";
import {
  type HostedSpaceComposer,
  HostedSpaceComposerPopover,
  SpaceComposerPopover,
} from "./SpaceComposerPopover";
import {
  CreateSpaceAutomationDialog,
  type SpaceAutomationDraft,
} from "../ui/CreateSpaceAutomationDialog";
import type { SpaceGestureGate } from "./spaceGestureGate";
import { createSpaceGestureGate } from "./spaceGestureGate";
import {
  spaceSessionStarting,
  onSpaceSessionStarting,
  openSpaceInSession,
  quoteInSpaceSession,
  requestSpaceAction,
  spaceSelectionQuote,
} from "./spaceSession";
import type { Space, SpaceContent } from "../api/spaceApi";
import {
  callSpaceRpc,
  getSpaceActionProgress,
  listViewerSessions,
  reportSpaceFrameError,
} from "../api/spaceApi";
import type {
  SpaceCapability,
  SpaceFrameErrorCategory,
  SpaceInitContext,
  SpaceMethod,
  SpaceSessionListRequest,
  SpaceTheme,
} from "../sdk/spaceProtocol";
import {
  SPACE_CONNECT_MESSAGE_TYPE,
  SPACE_ERROR_CODES,
  SPACE_HELLO_MESSAGE_TYPE,
  SPACE_LEAVING_MESSAGE_TYPE,
  SPACE_LIMITS,
  SPACE_PROTOCOL_VERSION,
} from "../sdk/spaceProtocol";
import {
  createFrameErrorReporter,
  isFrameErrorReportFor,
  type FrameErrorReporter,
} from "./spaceFrameErrors";
import { buildOmnigentSdkBootstrapScript } from "../sdk/omnigentSdkRuntimeSource";
import { SPACE_DESIGN_KIT_CSS, readSpaceTheme } from "../sdk/spaceDesignKit";

/**
 * Policy for the uploaded document. Inline script and style only (the space is one
 * self-contained HTML file); no network requests, forms, plugins, or workers. Its own
 * navigation is limited by the host document `buildSpaceHostDocument` builds around it.
 * See designs/SPACES.md, "What space code can send out".
 */
export const SPACE_CONTENT_SECURITY_POLICY = [
  "default-src 'none'",
  "script-src 'unsafe-inline'",
  "style-src 'unsafe-inline'",
  "img-src data: blob:",
  "font-src data:",
  "media-src 'none'",
  "connect-src 'none'",
  "frame-src 'none'",
  "child-src 'none'",
  "worker-src 'none'",
  "object-src 'none'",
  "form-action 'none'",
  "manifest-src 'none'",
  "base-uri 'none'",
  // For browsers that add this directive. As of December 2026 Chromium, Firefox and WebKit ignore
  // it, so WebRTC in a nested document stays a way out (`designs/SPACES.md`).
  "webrtc 'block'",
].join("; ");

/** Scripts only: an opaque origin, no forms, pop-ups, top navigation, or same-origin access. */
export const SPACE_FRAME_SANDBOX = "allow-scripts";

const LEADING_DOCTYPE = /^\s*<!doctype[^>]*>/i;

/**
 * The frame's document: the CSP, the design kit and the SDK bootstrap precede the space's content
 * (after its doctype, for standards mode), and DNS prefetching is off. The kit's token values
 * arrive from the host after connecting. A later frame navigation closes the bridge
 * (`handleFrameLoad`).
 */
export function buildSpaceFrameDocument(html: string, bootstrapScript: string): string {
  const doctype = LEADING_DOCTYPE.exec(html)?.[0].trim() ?? "<!DOCTYPE html>";
  const body = html.replace(LEADING_DOCTYPE, "");
  const policy = SPACE_CONTENT_SECURITY_POLICY.replace(/"/g, "&quot;");
  return `${doctype}<meta http-equiv="Content-Security-Policy" content="${policy}"><meta http-equiv="x-dns-prefetch-control" content="off"><style id="omni-kit">${SPACE_DESIGN_KIT_CSS}</style><style id="omni-theme"></style><script>${bootstrapScript}</script>\n${body}`;
}

/**
 * The app's current look. An embedded app puts its theme on scoped roots rather than on the
 * document, so the innermost root holds the values and the scheme may be on either root.
 */
export function currentSpaceTheme(): SpaceTheme {
  const roots = getThemeRoots();
  const root = roots[roots.length - 1] ?? document.documentElement;
  // The document's own size is fixed for the layout grid; the app's text size lives on the body.
  const text = root === document.documentElement ? document.body : root;
  return readSpaceTheme({
    root,
    dark: roots.some((candidate) => candidate.classList.contains("dark")),
    text,
    computed: (element) => getComputedStyle(element as Element),
  });
}

/**
 * Calls `onChange` when a theme root or the document's own look changes, including the app's
 * text size crossing its desktop/mobile breakpoint. Returns a stop function.
 */
export function watchSpaceTheme(onChange: () => void): () => void {
  const observer = new MutationObserver(onChange);
  const targets = new Set<Element>([document.documentElement, ...getThemeRoots()]);
  for (const target of targets) {
    observer.observe(target, {
      attributes: true,
      attributeFilter: ["class", "data-theme", "style"],
    });
  }
  // The app's mobile breakpoint (index.css `--breakpoint-md`) changes the body's text size.
  const mobileQuery =
    typeof window.matchMedia === "function" ? window.matchMedia(UI_FONT_SIZE_MOBILE_QUERY) : null;
  mobileQuery?.addEventListener("change", onChange);
  return () => {
    observer.disconnect();
    mobileQuery?.removeEventListener("change", onChange);
  };
}

/**
 * The space frame's accessible name. It stays fixed: the host document is memoized on the
 * space's content, and a changed title in it would reload the frame.
 */
const SPACE_CONTENT_TITLE = "Space content";

/** Sizes the host document so the space frame fills it, with no gap around it. */
const SPACE_HOST_DOCUMENT_STYLE =
  "html,body{margin:0;height:100%;overflow:hidden}iframe{display:block;width:100%;height:100%;border:0}";

/** Relays messages between the app and the space frame, and reports a second load of the frame. */
const SPACE_RELAY_SCRIPT = `(function () {
  var space = document.getElementById('space');
  var frameId = document.body.getAttribute('data-frame-id');
  var nonce = document.body.getAttribute('data-nonce');
  var loads = 0;
  window.addEventListener('message', function (event) {
    if (event.source === window.parent) {
      space.contentWindow.postMessage(event.data, '*', event.ports);
    } else if (event.source === space.contentWindow) {
      window.parent.postMessage(event.data, '*');
    }
  });
  space.addEventListener('load', function () {
    loads += 1;
    if (loads > 1) {
      window.parent.postMessage({ type: '${SPACE_LEAVING_MESSAGE_TYPE}', frameId: frameId, nonce: nonce }, '*');
    }
  });
})();`;

function escapeAttribute(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/**
 * The document the app embeds for a space. The space frame is its child, so its
 * `frame-src 'none'` policy limits the space's own navigation. Only this document is affected:
 * the app's other frames keep their own policy. Messages between the app and the space frame go
 * through its relay.
 */
export function buildSpaceHostDocument(
  spaceDocument: string,
  mount: { frameId: string; nonce: string },
): string {
  return (
    `<!DOCTYPE html><html><head><meta charset="utf-8">` +
    `<meta http-equiv="Content-Security-Policy" content="frame-src 'none'">` +
    `<style>${SPACE_HOST_DOCUMENT_STYLE}</style></head>` +
    `<body data-frame-id="${escapeAttribute(mount.frameId)}" data-nonce="${escapeAttribute(mount.nonce)}">` +
    `<iframe id="space" title="${SPACE_CONTENT_TITLE}" sandbox="${SPACE_FRAME_SANDBOX}" allow="" referrerpolicy="no-referrer" ` +
    `srcdoc="${escapeAttribute(spaceDocument)}"></iframe>` +
    `<script>${SPACE_RELAY_SCRIPT}</script></body></html>`
  );
}

const KNOWN_CAPABILITIES: ReadonlySet<string> = new Set<SpaceCapability>([
  "data.read",
  "data.write",
  "sessions.read",
  "tickets.read",
]);

function grantedCapabilities(content: SpaceContent): SpaceCapability[] {
  return content.capabilities.filter((capability): capability is SpaceCapability =>
    KNOWN_CAPABILITIES.has(capability),
  );
}

function randomNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function isLeavingFor(data: unknown, frameId: string, nonce: string): boolean {
  return (
    typeof data === "object" &&
    data !== null &&
    "type" in data &&
    data.type === SPACE_LEAVING_MESSAGE_TYPE &&
    "frameId" in data &&
    data.frameId === frameId &&
    "nonce" in data &&
    data.nonce === nonce
  );
}

function isHelloFor(data: unknown, frameId: string, nonce: string): boolean {
  return (
    typeof data === "object" &&
    data !== null &&
    "type" in data &&
    data.type === SPACE_HELLO_MESSAGE_TYPE &&
    "frameId" in data &&
    data.frameId === frameId &&
    "nonce" in data &&
    data.nonce === nonce
  );
}

// The selection popup's buttons sit centered above the point; keep them over the frame.
const POPUP_HALF_WIDTH = 160;
const POPUP_HEIGHT = 40;

/** Where the selection popup goes: above the selection, kept within the frame's area. */
export function selectionPopupPosition(
  area: { left: number; top: number; right: number; bottom: number },
  rect: SpaceSelection["rect"],
): { x: number; y: number } {
  const clamp = (value: number, min: number, max: number) =>
    min > max ? (min + max) / 2 : Math.min(Math.max(value, min), max);
  return {
    x: clamp(
      area.left + rect.x + rect.width / 2,
      area.left + POPUP_HALF_WIDTH,
      area.right - POPUP_HALF_WIDTH,
    ),
    y: clamp(area.top + rect.y, area.top + POPUP_HEIGHT, area.bottom),
  };
}

export interface SpaceFrameProps {
  app: Space;
  /** Published content. Remount the frame (by `key`) when the revision changes. */
  content: SpaceContent;
  onRevisionChanged: () => void;
  /** A template preview: data lives in memory, and actions, navigation and selections are off. */
  preview?: boolean;
  /** A preview's starting records. Remount the frame (by `key`) to start it with other records. */
  previewRecords?: PreviewRecords;
  /**
   * The session the space shows beside, in that session's side panel. Its actions and quotes go
   * there; without it they go to the viewer's space session.
   */
  sessionId?: string;
  /** Adds Add comment to a selection's buttons. */
  onAddComment?: (selection: SpaceSelection) => void;
  /** The comments panel stacks below it on small screens, so the frame may shrink to fit. */
  commentsStacked?: boolean;
  /**
   * The Factory project whose Home tab shows this space. Its tickets are readable by the space's
   * `tickets.v1.*` calls without naming it; a space opened on its own can name any project.
   */
  ticketsProject?: { id: string; name: string };
  /** The signed-in viewer's Factory user id, so ticket reads can say which tickets are theirs. */
  ticketsViewerId?: string | null;
  /** Whether the space is on screen (its project's Home tab, or its panel); ticket reads and prompts wait for it. */
  ticketsActive?: boolean;
  /**
   * For a page that shows the space outside any session (a project's Home): Reply keeps the page
   * and opens the space session's composer, this component, over the space.
   */
  hostedComposer?: HostedSpaceComposer;
  /**
   * Kept running off screen by the frame cache, to show again later. Its polls wait, and
   * nothing of it shows over the page the viewer is on.
   */
  parked?: boolean;
  /** Told when the frame's page can't be kept: it stopped, or never connected. */
  onStopped?: () => void;
  /** Told when the frame's page has connected, from when it can be kept. */
  onStarted?: () => void;
}

interface PendingConfirmation {
  resolve: (allowed: boolean) => void;
  /** What an Allow remembers, captured when the question opened; none in a preview. */
  scope: SpaceConsentScope | null;
}

/** A question about reading one project's tickets, with the project's name as the prompt shows it. */
interface PendingTicketsAccess extends PendingConfirmation {
  projectId: string;
  /** Null while a named project's name is being looked up; the question shows once it is set. */
  projectName: string | null;
  /** Calls waiting on the question; when the last one ends before it shows, it leaves the line. */
  waiters: number;
  reject: (error: unknown) => void;
}

/** How long a named project's lookup may take before its read fails and the line moves on. */
const TICKET_PROJECT_LOOKUP_TIMEOUT_MS = 10_000;

/** Named projects (not the Home project) a page load may ask about before it refuses the rest. */
const MAX_NAMED_TICKET_PROJECTS = 5;

/** Ticket reads are refused while the frame is parked, or away from its project's Home tab. */
function ticketsHiddenError(inHome: boolean): BridgeError {
  return new BridgeError(
    "UNAVAILABLE",
    inHome
      ? "Open the project's Home tab to read its tickets."
      : "Show this space to read tickets.",
  );
}

/** A refusal for a declined prompt, and the same one for a project the viewer cannot see. */
function ticketsDeclinedError(): BridgeError {
  return new BridgeError(
    "PERMISSION_DENIED",
    "The viewer did not allow this space to read this project's tickets.",
  );
}

/** A session's answer UI the frame asked to show, named by the token the frame got back. */
interface ShownPendingInput {
  token: string;
  sessionId: string;
  rect: SpacePendingInputShowRequest["rect"];
}

const NO_ROWS: Conversation[] = [];

/** The waiting prompts behind the frame's sessions waiting for input, as their snapshots hold them. */
interface PendingApprovalsState {
  /** Each session's own waiting prompts, from its snapshot alone, for its answer UI. */
  bySession: Record<string, InboxItem[]>;
  /** Sessions whose snapshot failed to load. */
  failed: string[];
  /** Whether a snapshot is still loading, so a session's kind may not be known yet. */
  loading: boolean;
  /** Changes when the snapshots refetch. */
  versionKey: string;
  /** False until the snapshots' first report. */
  reported: boolean;
}

const NO_PENDING_APPROVALS: PendingApprovalsState = {
  bySession: {},
  failed: [],
  loading: false,
  versionKey: "",
  reported: false,
};

/**
 * Fetches the waiting prompts of `rows` the way the Inbox does and reports them. Mounted only once
 * the frame asked about pending input and the viewer allowed it.
 */
function PendingApprovalsSource({
  rows,
  onChange,
}: {
  rows: Conversation[];
  onChange: (state: PendingApprovalsState) => void;
}) {
  const { sources, snapshotQueries } = usePendingApprovalItems(rows);
  // A snapshot with no data yet, neither loaded nor failed.
  const loading = snapshotQueries.some((query) => query.isPending);
  const versionKey = snapshotQueries.map((query) => query.dataUpdatedAt ?? 0).join(",");
  const pendingRows = rows.filter((row) => (row.pending_elicitations_count ?? 0) > 0);
  const failed = pendingRows.filter((_row, index) => snapshotQueries[index]?.isError);
  const itemsKey = [
    ...sources.map(
      (source) => `${source.row.id}:${source.pendingElicitations.map(elicitationKey).join("|")}`,
    ),
    ...failed.map((row) => `!${row.id}`),
  ].join(",");
  const latest = useRef({ sources, failed });
  latest.current = { sources, failed };
  useEffect(() => {
    const current = latest.current;
    onChange({
      // A prompt mirrored into a parent's snapshot shows under both sessions' answer UIs.
      bySession: Object.fromEntries(
        current.sources.map((source) => [source.row.id, collectInboxItems([source])]),
      ),
      failed: current.failed.map((row) => row.id),
      loading,
      versionKey,
      reported: true,
    });
  }, [itemsKey, loading, onChange, versionKey]);
  useEffect(() => () => onChange(NO_PENDING_APPROVALS), [onChange]);
  return null;
}
function elicitationKey(raw: Record<string, unknown>): string {
  return typeof raw.elicitation_id === "string" ? raw.elicitation_id : "";
}

// How long a read of the sessions waiting for input waits for their prompts' kinds to load.
const PENDING_INPUT_KINDS_WAIT_MS = 5_000;
// How long the space gets to re-render the control that opened an answer sheet before focus returns.
const PENDING_INPUT_FOCUS_RETURN_MS = 100;
// Extra time after that for the frame to get the focus event and take focus.
const PENDING_INPUT_FOCUS_IGNORE_MS = 400;

interface FrameMount {
  frameId: string;
  nonce: string;
}

function newMount(): FrameMount {
  return { frameId: `omnigent-space-${randomUUID()}`, nonce: randomNonce() };
}

/**
 * Runs a space's published HTML in a sandboxed frame (or the host's own frame) and answers its
 * SDK calls over one MessagePort per frame document.
 */
/**
 * Whether the frame's page is off screen to it: parked, or on a surface that does not show it now.
 * A caller that does not say (a template preview) leaves it on screen.
 */
/** Whether the browser tab is in the background, which parks the space's update socket too. */
function documentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

function frameOffScreen(parked: boolean, ticketsActive: boolean | undefined): boolean {
  return parked || ticketsActive === false;
}

export function SpaceFrame({
  app,
  content,
  onRevisionChanged,
  preview = false,
  previewRecords,
  sessionId,
  onAddComment,
  commentsStacked = false,
  ticketsProject,
  ticketsViewerId = null,
  ticketsActive,
  hostedComposer,
  parked = false,
  onStopped,
  onStarted,
}: SpaceFrameProps) {
  const HostFrame = getOmnigentSpaceFrame();
  // One reader per mount, so identical ticket reads within its window share one request.
  const [ticketReader] = useState(() => createSpaceTicketReader());
  // A preview's data is seeded once, when its frame mounts; a new set of records remounts it.
  const [previewRpc] = useState(() => createPreviewRpc(undefined, previewRecords));
  const colorScheme = useResolvedThemeMode();
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const frameWindowRef = useRef<Window | null>(null);
  const pendingHelloRef = useRef<unknown>(undefined);
  const bridgeRef = useRef<SpaceBridge | null>(null);
  const pushRef = useRef<SpacePushSubscription | null>(null);
  // A document gets one port. A later load is a reload or a navigation away, which gets a fresh
  // document and nonce, so a page the frame navigated to can never take over the port.
  const handshakeDoneRef = useRef(false);
  const loadsRef = useRef(0);
  const [mount, setMount] = useState(newMount);
  // The viewer's answer to letting this mount read their sessions, asked once per page load.
  const [sessionsAccess, setSessionsAccess] = useState<PendingConfirmation | null>(null);
  const sessionsAccessRef = useRef<Promise<boolean> | null>(null);
  const pendingSessionsAccessRef = useRef<PendingConfirmation | null>(null);
  const sessionsShownAtRef = useRef<number | null>(null);
  const shownSessionsAccess = parked ? null : sessionsAccess;
  useLayoutEffect(() => {
    sessionsShownAtRef.current = shownSessionsAccess === null ? null : Date.now();
  }, [shownSessionsAccess]);
  const declineSessionsAccessRef = useRef<HTMLButtonElement>(null);
  // The viewer's answers to reading each project's tickets, asked once per project and page load.
  // One question is open at a time; the others wait in arrival order.
  const [ticketsAccess, setTicketsAccess] = useState<PendingTicketsAccess | null>(null);
  const ticketsQueueRef = useRef<PendingTicketsAccess[]>([]);
  const ticketsAccessByProjectRef = useRef(new Map<string, Promise<boolean>>());
  const ticketsAskedProjectsRef = useRef(new Set<string>());
  // When the visible question appeared, so input waits for its arm delay.
  const ticketsShownAtRef = useRef<number | null>(null);
  const shownTicketsAccess = !parked && ticketsActive === true ? ticketsAccess : null;
  useLayoutEffect(() => {
    ticketsShownAtRef.current = shownTicketsAccess === null ? null : Date.now();
  }, [shownTicketsAccess]);
  const declineTicketsAccessRef = useRef<HTMLButtonElement>(null);
  // The consent decisions open now; the calls they hold wait while any is open.
  const consentWaitsRef = useRef(new Set<"sessions" | "tickets">());
  // New automation the space opened, for the viewer to review and save.
  const [automationDraft, setAutomationDraft] = useState<SpaceAutomationDraft | null>(null);
  const [closedReason, setClosedReason] = useState<"protocol_violations" | "navigated" | null>(
    null,
  );

  // Read through refs so a re-render (for example a theme toggle) does not tear down the port.
  // `ticketsProject` is set only on a Factory project's Home tab, the one place that routes a
  // space's actions to the project's router session (the server checks the link).
  const latestRef = useRef({
    app,
    content,
    onRevisionChanged,
    colorScheme,
    sessionId,
    ticketsProject,
    ticketsViewerId,
    ticketsActive,
    homeProjectId: ticketsProject?.id,
    hostedComposer,
  });
  latestRef.current = {
    app,
    content,
    onRevisionChanged,
    colorScheme,
    sessionId,
    ticketsProject,
    ticketsViewerId,
    ticketsActive,
    homeProjectId: ticketsProject?.id,
    hostedComposer,
  };
  const onStoppedRef = useRef(onStopped);
  onStoppedRef.current = onStopped;
  const onStartedRef = useRef(onStarted);
  onStartedRef.current = onStarted;
  // Aborted when the frame is parked, and replaced for the next time it shows.
  const leavingRef = useRef(new AbortController());
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  // Counts the times the page stopped showing the space, so a Reply started before ends.
  const hiddenCountRef = useRef(0);
  useEffect(() => {
    if (ticketsActive === false) hiddenCountRef.current += 1;
  }, [ticketsActive]);

  // Errors this mount reports to the server, checked and throttled. A new mount gets a new
  // reporter (see the effect below); a preview reports nothing.
  const reporterRef = useRef<FrameErrorReporter | null>(null);
  const parkedRef = useRef(parked);
  parkedRef.current = parked;
  // A parked frame sends nothing, its error reports included.
  const reportFrameError = useCallback(
    (category: SpaceFrameErrorCategory, detail?: string) => {
      if (!preview && !parkedRef.current) reporterRef.current?.report(category, detail);
    },
    [preview],
  );

  // A change of the app's scheme or palette reaches the frame live, without reloading it.
  useEffect(() => watchSpaceTheme(() => bridgeRef.current?.setTheme(currentSpaceTheme())), []);
  useEffect(() => {
    bridgeRef.current?.setTheme(currentSpaceTheme());
  }, [colorScheme]);

  const htmlContent = useMemo(
    () => buildSpaceFrameDocument(content.html, buildOmnigentSdkBootstrapScript(mount)),
    [content.html, mount],
  );
  const hostDocument = useMemo(
    () => buildSpaceHostDocument(htmlContent, mount),
    [htmlContent, mount],
  );

  // Actions and navigation need a gesture inside the space (see `spaceGestureGate`).
  const frameHostRef = useRef<HTMLDivElement>(null);
  const gateRef = useRef<SpaceGestureGate | null>(null);
  useEffect(() => {
    const frameHost = frameHostRef.current;
    if (!frameHost) {
      return undefined;
    }
    const gate = createSpaceGestureGate({ frameHost });
    gateRef.current = gate;
    return () => {
      gate.dispose();
      gateRef.current = null;
    };
  }, []);
  const claimGesture = useCallback(() => gateRef.current?.claim() ?? false, []);

  const navigate = useNavigate();
  const rebasePath = useRebasePath();
  const automationsEnabled = useAutomationsEnabled();
  const navigationRef = useRef({ navigate, rebasePath, automationsEnabled });
  navigationRef.current = { navigate, rebasePath, automationsEnabled };
  const goTo = useCallback((path: string) => navigationRef.current.navigate(path), []);

  const openPage = useCallback(
    (request: SpacePageRequest) => {
      // Where automations are off, New automation could never save.
      if (request.kind === "newAutomation" && !navigationRef.current.automationsEnabled) {
        throw new BridgeError("UNAVAILABLE", "Automations aren't available here.");
      }
      // Without a click inside the space, the frame cannot open or replace pages.
      if (!claimGesture()) {
        return false;
      }
      const current = { id: latestRef.current.app.id, name: latestRef.current.app.name };
      let path: string;
      let createSessionMenu = false;
      let review: SpacePromptReview | null = null;
      switch (request.kind) {
        case "newSession": {
          const prompt = request.prompt ? composeSpaceContextPrompt(request.prompt, current) : "";
          // A full screen space stays so: New session's composer holds the prompt, and the
          // Create session menu beside the space starts the session.
          createSessionMenu = request.display === "panel" && spaceFillsScreen(current.id);
          // Full screen hides the composer, so the menu shows what Create session would send
          // and where it came from: confirming the session must not confirm unseen text.
          if (createSessionMenu && prompt) {
            review = { prompt, spaceId: current.id, spaceName: current.name };
          }
          path =
            request.display === "panel"
              ? spaceBoardNewSessionUrl(current.id, prompt, { fullScreen: createSessionMenu })
              : spaceNewSessionUrl(prompt);
          break;
        }
        case "newAutomation":
          // Over the space, whatever the display: a link to Automations in a new tab or another
          // page can lose the dialog on the way (an embedding console's redirect drops it).
          setAutomationDraft({
            name: request.name,
            prompt: composeSpaceContextPrompt(request.prompt, current),
            ...(request.schedule ? { schedule: request.schedule } : {}),
          });
          return true;
        case "openUrl":
          window.open(request.url, "_blank", "noopener,noreferrer");
          return true;
        case "openSession":
          if (request.display === "panel") {
            // The session opens with this space in its side panel, linked there first (the
            // panel lists only linked spaces). A cited session does not take the space's
            // actions; those keep going to the viewer's space session.
            void openSpaceInSession(current.id, request.sessionId, navigationRef.current.navigate, {
              handlesActions: false,
            });
            return true;
          }
          path = spaceSessionUrl(request.sessionId);
          break;
      }
      if (request.display === "tab") {
        // Under the deployment's base path too, which a new tab does not get from the router.
        const href = withBasePath(navigationRef.current.rebasePath(path));
        window.open(new URL(href, window.location.origin).href, "_blank", "noopener,noreferrer");
      } else {
        navigationRef.current.navigate(path);
        if (createSessionMenu) requestSpaceCreateSessionMenu(review);
      }
      return true;
    },
    [claimGesture],
  );

  const requestAction = useCallback(
    async (request: SpaceActionRequest, signal: AbortSignal) => {
      if (!claimGesture()) {
        throw new BridgeError(
          "PERMISSION_DENIED",
          "Omnigent runs an action only right after a click in the space.",
        );
      }
      // Parking ends what the request would do next on screen (open New session and its menu),
      // as leaving the space always did. The request itself stays queued for its session.
      const leaving = leavingRef.current;
      const whileShown = new AbortController();
      const stop = () => whileShown.abort();
      signal.addEventListener("abort", stop, { once: true });
      leaving.signal.addEventListener("abort", stop, { once: true });
      if (signal.aborted || leaving.signal.aborted) stop();
      try {
        return await requestSpaceAction(
          latestRef.current.app,
          request,
          goTo,
          latestRef.current.sessionId,
          whileShown.signal,
          latestRef.current.homeProjectId,
        );
      } finally {
        signal.removeEventListener("abort", stop);
        leaving.signal.removeEventListener("abort", stop);
      }
    },
    [claimGesture, goTo],
  );

  const [selection, setSelection] = useState<SpaceSelection | null>(null);
  // Only a selection made in the space (focus is in it) gets the popup, so the frame cannot show
  // it over Omnigent while the viewer works elsewhere.
  const showSelection = useCallback((next: SpaceSelection | null) => {
    if (next === null || gateRef.current?.frameFocused()) {
      setSelection(next);
    }
  }, []);
  // A click anywhere in the page, including the popup's own buttons after they act, ends it.
  useEffect(() => {
    if (selection === null) {
      return undefined;
    }
    const clear = () => setSelection(null);
    document.addEventListener("click", clear);
    window.addEventListener("resize", clear);
    return () => {
      document.removeEventListener("click", clear);
      window.removeEventListener("resize", clear);
    };
  }, [selection]);
  const quoteSelection = useCallback(
    (kind: "reply" | "side_chat") => {
      if (selection === null) {
        return;
      }
      const current = latestRef.current.app;
      // Leaving the page (parked, hidden, or gone) ends what a Reply would open over it.
      const leaving = leavingRef.current;
      const hidden = hiddenCountRef.current;
      const wanted = () =>
        mountedRef.current &&
        !leaving.signal.aborted &&
        !frameOffScreen(parkedRef.current, latestRef.current.ticketsActive) &&
        hiddenCountRef.current === hidden;
      void quoteInSpaceSession(
        current,
        kind,
        spaceSelectionQuote(current, selection),
        goTo,
        latestRef.current.sessionId,
        selection.rect,
        { replyInPlace: latestRef.current.hostedComposer !== undefined, wanted },
      ).catch(() => undefined);
    },
    [goTo, selection],
  );
  const popupPosition = useMemo(() => {
    const area = frameHostRef.current?.getBoundingClientRect();
    if (selection === null || !area) {
      return null;
    }
    return selectionPopupPosition(area, selection.rect);
  }, [selection]);
  const selectionAnnouncement =
    selection === null
      ? ""
      : `Text selected. Actions: Reply, Ask in side chat${onAddComment ? ", Add comment" : ""}.`;

  const actionProgress = useCallback(async (actionIds: string[], signal: AbortSignal) => {
    const items = await getSpaceActionProgress(latestRef.current.app.id, actionIds, signal);
    return items.map((item) => ({ ...item }));
  }, []);

  // Pauses the deadlines of the calls a consent decision holds, while any decision is open.
  const setConsentWaiting = useCallback((kind: "sessions" | "tickets", waiting: boolean) => {
    const waits = consentWaitsRef.current;
    if (waiting) waits.add(kind);
    else waits.delete(kind);
    bridgeRef.current?.setConsentPending(waits.size > 0);
  }, []);

  // The scope a consent decision covers, from what is on screen now. Tickets name their project.
  const consentScopeFor = useCallback(
    (kind: SpaceConsentKind, projectId?: string): SpaceConsentScope | null => {
      if (preview) return null;
      const latest = latestRef.current;
      // The username alone would carry an Allow to an account that later takes the same name.
      const viewerId = latest.app.viewer_principal_id;
      if (viewerId === undefined) return null;
      if (kind === "tickets" && projectId === undefined) return null;
      return {
        kind,
        viewerId,
        spaceId: latest.app.id,
        ...(kind === "tickets" ? { projectId } : {}),
        revisionId: latest.content.revision_id,
        ownsSpace: latest.app.owner_id === latest.app.viewer_id,
        capabilities: latest.content.capabilities,
      };
    },
    [preview],
  );

  // A space that can read sessions and write shared data could copy what it learns about the
  // viewer's sessions where its author can read them, so the viewer decides first. Allow is
  // remembered in this browser; Don't allow lasts for this page load; Not now asks again.
  const askSessionsAccess = useCallback(() => {
    sessionsAccessRef.current ??= new Promise<boolean>((resolve) => {
      const scope = consentScopeFor("sessions");
      if (scope !== null && isSpaceConsentRemembered(scope)) {
        resolve(true);
        return;
      }
      const pending = { resolve, scope };
      pendingSessionsAccessRef.current = pending;
      setSessionsAccess(pending);
      setConsentWaiting("sessions", true);
    });
    return sessionsAccessRef.current;
  }, [consentScopeFor, setConsentWaiting]);

  // Queues a question about a project's tickets; the first one in line is the one shown.
  // Keep questions in request order, whichever lookup finishes first. Calls wait only while
  // the first one can show.
  const showNextTicketsAccess = useCallback(() => {
    const head = ticketsQueueRef.current[0];
    const shown = head !== undefined && head.projectName !== null ? head : null;
    setTicketsAccess(shown);
    setConsentWaiting("tickets", shown !== null);
  }, [setConsentWaiting]);

  // Space code that reads a project's tickets could copy them where others who can reach the
  // space see them, and only the server knows who can, so the viewer decides first, for each
  // project. The same answers as for sessions apply; a remembered Allow replaces only the question.
  // `homeName` is set for the Home project; any other project is looked up for its name.
  const askTicketsAccess = useCallback(
    (projectId: string, homeName: string | undefined, signal: AbortSignal) => {
      const decisions = ticketsAccessByProjectRef.current;
      const queue = ticketsQueueRef.current;
      // A question not yet on screen leaves the line once no call waits on it.
      const waitOn = (pending: PendingTicketsAccess) => {
        pending.waiters += 1;
        const leave = () => {
          pending.waiters -= 1;
          const index = queue.indexOf(pending);
          const shown = index === 0 && pending.projectName !== null;
          if (pending.waiters > 0 || shown || index < 0) return;
          queue.splice(index, 1);
          decisions.delete(projectId);
          pending.reject(
            new BridgeError("CANCELLED", "The call ended before the question showed."),
          );
          showNextTicketsAccess();
        };
        if (signal.aborted) leave();
        else signal.addEventListener("abort", leave, { once: true });
      };
      const decided = decisions.get(projectId);
      if (decided !== undefined) {
        const waiting = queue.find((pending) => pending.projectId === projectId);
        if (waiting !== undefined) waitOn(waiting);
        return decided;
      }
      const scope = consentScopeFor("tickets", projectId);
      const asked = ticketsAskedProjectsRef.current;
      let decision: Promise<boolean>;
      if (scope !== null && isSpaceConsentRemembered(scope)) {
        decision = Promise.resolve(true);
      } else if (
        // The limit comes before the lookup, so space code cannot make the host look up, or
        // ask about, more than a few projects in one page load.
        homeName === undefined &&
        !asked.has(projectId) &&
        asked.size >= MAX_NAMED_TICKET_PROJECTS
      ) {
        // Not kept: every ID past the limit would otherwise add to the map for the page load.
        return Promise.resolve(false);
      } else {
        if (homeName === undefined) asked.add(projectId);
        let pending: PendingTicketsAccess | undefined;
        decision = new Promise<boolean>((resolve, reject) => {
          pending = {
            projectId,
            projectName: homeName ?? null,
            waiters: 0,
            resolve,
            reject,
            scope,
          };
          queue.push(pending);
        });
        const question = pending as PendingTicketsAccess;
        showNextTicketsAccess();
        waitOn(question);
        if (homeName === undefined) {
          lookupTicketProjectName(
            projectId,
            AbortSignal.timeout(TICKET_PROJECT_LOOKUP_TIMEOUT_MS),
          ).then(
            (name) => {
              // A question that left the line, or a page that stopped, asks nothing.
              if (!queue.includes(question) || ticketsQueueRef.current !== queue) return;
              question.projectName = name;
              showNextTicketsAccess();
            },
            (error: unknown) => {
              const index = queue.indexOf(question);
              if (index < 0 || ticketsQueueRef.current !== queue) return;
              queue.splice(index, 1);
              showNextTicketsAccess();
              // A project the viewer cannot see is refused as a declined prompt is, for the page
              // load; any other failure is not kept, so the next read looks it up again.
              if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
                question.resolve(false);
                return;
              }
              if (decisions.get(projectId) === decision) decisions.delete(projectId);
              question.reject(
                error instanceof ApiError
                  ? error
                  : new BridgeError("UNAVAILABLE", "The project could not be looked up in time."),
              );
            },
          );
        }
      }
      decisions.set(projectId, decision);
      return decision;
    },
    [consentScopeFor, showNextTicketsAccess],
  );

  const listSessions = useCallback(
    async (request: SpaceSessionListRequest, signal: AbortSignal) => {
      if (!(await askSessionsAccess())) {
        return null;
      }
      return listViewerSessions(request, signal);
    },
    [askSessionsAccess],
  );

  // The viewer's sessions waiting for their answer: the Inbox's rows, with answers in flight
  // already subtracted, and their prompts once the frame has asked and the viewer allowed it.
  const sidebar = useContext(SidebarDataContext);
  const [pendingInputActive, setPendingInputActive] = useState(false);
  const [pendingApprovals, setPendingApprovals] =
    useState<PendingApprovalsState>(NO_PENDING_APPROVALS);
  const pendingRows = sidebar?.inboxRows ?? NO_ROWS;
  // A row's prompts stay while its snapshot reloads or fails, so its children stay listed. They
  // follow the server's counts: an answer in flight doesn't erase what the server still mirrors.
  const retainedItemsRef = useRef<Record<string, readonly InboxItem[]>>({});
  const retainedItems = retainedItemsBySession(
    sidebar?.serverInboxRows ?? NO_ROWS,
    pendingApprovals.bySession,
    retainedItemsRef.current,
  );
  retainedItemsRef.current = retainedItems;
  const pendingInputItems = spacePendingInputItems(pendingRows, retainedItems);
  const pendingInputKey = JSON.stringify(pendingInputItems);
  const pendingKindsLoading = !pendingApprovals.reported || pendingApprovals.loading;
  const snapshotVersionKey = pendingApprovals.versionKey;
  // The server's counts, before answers in flight are subtracted: a confirmed answer.
  const serverPendingRows = sidebar?.serverInboxRows ?? NO_ROWS;
  const serverPendingInputKey = JSON.stringify(
    spacePendingInputItems(serverPendingRows, retainedItems),
  );
  const pendingLatest = {
    items: pendingInputItems,
    rows: pendingRows,
    serverRows: serverPendingRows,
    sidebar,
    bySession: retainedItems,
    loadedBySession: pendingApprovals.bySession,
    failed: pendingApprovals.failed,
    kindsReady: pendingInputActive && !pendingKindsLoading,
  };
  const pendingLatestRef = useRef(pendingLatest);
  pendingLatestRef.current = pendingLatest;
  const kindsWaitersRef = useRef<(() => void)[]>([]);
  useEffect(() => {
    if (!pendingInputActive || pendingKindsLoading) return;
    const waiters = kindsWaitersRef.current;
    kindsWaitersRef.current = [];
    for (const resolve of waiters) resolve();
  });

  // Whether a session waits, with answers in flight subtracted or (`confirmed`) by the server's
  // count: `unknown` when the session isn't among the loaded rows (for example, pushed out of the
  // sidebar's window), which is not an answer.
  // A child session has no row: it waits while a row mirrors its prompts, and is answered once
  // that row's loaded snapshot no longer does, or the row has nothing waiting. While the row's
  // snapshot reloads or fails, the child keeps waiting: that says nothing about an answer.
  const mirroredUnderRef = useRef(new Map<string, string>());
  const sessionState = useCallback(
    (waitingSessionId: string, { confirmed = false } = {}): "waiting" | "answered" | "unknown" => {
      const latest = pendingLatestRef.current;
      const rows = confirmed ? latest.serverRows : latest.rows;
      const row = rows.find((candidate) => candidate.id === waitingSessionId);
      if (row) return (row.pending_elicitations_count ?? 0) > 0 ? "waiting" : "answered";
      const target = pendingInputTargets(rows, latest.bySession).get(waitingSessionId);
      if (target) {
        mirroredUnderRef.current.set(waitingSessionId, target.rowId);
        return "waiting";
      }
      const parentId = mirroredUnderRef.current.get(waitingSessionId);
      const parent =
        parentId === undefined ? undefined : rows.find((candidate) => candidate.id === parentId);
      if (!parent || parentId === undefined) return "unknown";
      if ((parent.pending_elicitations_count ?? 0) <= 0) return "answered";
      const loaded =
        Object.hasOwn(latest.loadedBySession, parentId) && !latest.failed.includes(parentId);
      return loaded ? "answered" : "waiting";
    },
    [],
  );
  const sessionWaits = useCallback(
    (waitingSessionId: string) => sessionState(waitingSessionId) === "waiting",
    [sessionState],
  );
  // Sessions observed waiting while subscribed. A session is reported as answered only once the
  // server's count confirms it (not while an answer is still in flight), and `unknown` (evicted
  // from the loaded rows) drops it without reporting an answer.
  const observedWaitingRef = useRef(new Set<string>());
  useEffect(() => {
    // A parked frame hears what changed once it shows again.
    if (!pendingInputActive || parked) return;
    const latest = pendingLatestRef.current;
    // Record which parent row mirrors each waiting child before it leaves, so answering it outside
    // the space's popover still resolves as answered instead of unknown.
    for (const [targetId, target] of pendingInputTargets(latest.serverRows, latest.bySession)) {
      if (target.rowId !== targetId) mirroredUnderRef.current.set(targetId, target.rowId);
    }
    const items = latest.items;
    const observed = observedWaitingRef.current;
    for (const item of items) observed.add(item.sessionId);
    const answered: string[] = [];
    for (const waitingId of [...observed]) {
      const state = sessionState(waitingId, { confirmed: true });
      if (state === "answered") {
        answered.push(waitingId);
        observed.delete(waitingId);
      } else if (state === "unknown") {
        observed.delete(waitingId);
      }
    }
    bridgeRef.current?.setPendingInput(items, answered);
  }, [pendingInputActive, parked, pendingInputKey, serverPendingInputKey, sessionState]);

  const readPendingInput = useCallback(
    async (signal: AbortSignal) => {
      if (!pendingLatestRef.current.sidebar) {
        throw new BridgeError("UNSUPPORTED", "This page cannot say which sessions need input.");
      }
      if (!(await askSessionsAccess())) {
        return null;
      }
      setPendingInputActive(true);
      // Wait briefly for the prompts' kinds; a slow snapshot leaves its session's kind "other".
      if (pendingLatestRef.current.kindsReady) return pendingLatestRef.current.items;
      await new Promise<void>((resolve) => {
        const timer = window.setTimeout(resolve, PENDING_INPUT_KINDS_WAIT_MS);
        const done = () => {
          window.clearTimeout(timer);
          resolve();
        };
        signal.addEventListener("abort", done, { once: true });
        kindsWaitersRef.current.push(done);
      });
      return pendingLatestRef.current.items;
    },
    [askSessionsAccess],
  );

  const [shownPendingInput, setShownPendingInput] = useState<ShownPendingInput | null>(null);
  const shownPendingInputRef = useRef<ShownPendingInput | null>(null);
  // `returnFocus` asks the space to focus the element that opened the answer UI again.
  const closePendingInput = useCallback(
    (returnFocus = false) => {
      const shown = shownPendingInputRef.current;
      if (!shown) return;
      shownPendingInputRef.current = null;
      setShownPendingInput(null);
      // Focus returning to the space's frame here (the popover's, and the space's own after the
      // event below) is not a gesture, so an old click must not let the next call through.
      if (returnFocus) {
        gateRef.current?.ignoreFrameFocusFor(
          PENDING_INPUT_FOCUS_RETURN_MS + PENDING_INPUT_FOCUS_IGNORE_MS,
        );
      }
      // Answered only once the server's count says so: a failed answer still waits, and a session
      // no longer loaded may still wait.
      const answered = sessionState(shown.sessionId, { confirmed: true }) === "answered";
      // Resolve showPendingInput right away so the space redraws before focus is restored.
      bridgeRef.current?.pendingInputClosed(shown.token, answered);
      if (!returnFocus) return;
      // After the space's close redraw settles, restore focus only if focus stayed in the space frame.
      window.setTimeout(() => {
        const spaceFrame = frameHostRef.current?.querySelector("iframe");
        if (spaceFrame != null && document.activeElement === spaceFrame) {
          bridgeRef.current?.returnPendingInputFocus(shown.token);
        }
      }, PENDING_INPUT_FOCUS_RETURN_MS);
    },
    [sessionState],
  );

  const showPendingInput = useCallback(
    async (request: SpacePendingInputShowRequest, signal: AbortSignal) => {
      // Like actions and navigation, it opens only right after a click inside the space.
      if (!claimGesture()) {
        throw new BridgeError(
          "PERMISSION_DENIED",
          "Omnigent shows a session's input only right after a click in the space.",
        );
      }
      if (!pendingLatestRef.current.sidebar) {
        throw new BridgeError("UNSUPPORTED", "This page cannot show a session's input.");
      }
      if (!(await askSessionsAccess())) {
        throw new BridgeError(
          "PERMISSION_DENIED",
          "The viewer did not allow this space to see their sessions.",
        );
      }
      // The frame stopped waiting (its deadline passed while the viewer decided): open nothing.
      if (signal.aborted) {
        throw new BridgeError("CANCELLED", "The call was cancelled.");
      }
      setPendingInputActive(true);
      if (!sessionWaits(request.sessionId)) {
        throw new BridgeError("NOT_FOUND", "That session isn't waiting for an answer.");
      }
      closePendingInput();
      const shown = { token: randomUUID(), sessionId: request.sessionId, rect: request.rect };
      shownPendingInputRef.current = shown;
      setShownPendingInput(shown);
      return { token: shown.token };
    },
    [askSessionsAccess, claimGesture, closePendingInput, sessionWaits],
  );

  // Answered here or anywhere else, the session stops waiting and its answer UI closes. It waits
  // for the server: until then an answer's card shows it sending, and a failed one comes back.
  const shownSessionWaits =
    shownPendingInput !== null &&
    sessionState(shownPendingInput.sessionId, { confirmed: true }) === "waiting";
  useEffect(() => {
    if (shownPendingInput !== null && !shownSessionWaits) {
      closePendingInput(false);
    }
  }, [closePendingInput, shownPendingInput, shownSessionWaits]);

  // The open card follows the server's counts, so an answer in flight keeps its card until confirmed.
  const shownTarget =
    shownPendingInput === null
      ? undefined
      : pendingInputTargets(serverPendingRows, retainedItems).get(shownPendingInput.sessionId);

  // Focus goes to the dialog's first button on every open: Radix focuses only when it mounts, and a
  // reopen during the close animation reuses the mounted dialog.
  useEffect(() => {
    if (sessionsAccess !== null) declineSessionsAccessRef.current?.focus();
  }, [sessionsAccess]);
  useEffect(() => {
    if (ticketsAccess !== null) declineTicketsAccessRef.current?.focus();
  }, [ticketsAccess]);

  const isAccessPromptReady = useCallback((shownAt: number | null) => {
    return (
      shownAt !== null &&
      !parkedRef.current &&
      Date.now() - shownAt >= SPACE_PENDING_INPUT_ARM_DELAY_MS
    );
  }, []);

  // "Don't allow" holds for the page load: the refused promise stays cached. Escape and the close
  // button only dismiss the dialog ("Not now"), so the next call asks again.
  const settleSessionsAccess = useCallback(
    (shown: PendingConfirmation | null, allowed: boolean, remembered = false) => {
      if (
        shown === null ||
        pendingSessionsAccessRef.current !== shown ||
        !isAccessPromptReady(sessionsShownAtRef.current)
      )
        return;
      pendingSessionsAccessRef.current = null;
      if (!allowed) {
        reportFrameError("consent_declined", "sessions_read");
        if (!remembered) sessionsAccessRef.current = null;
      }
      setConsentWaiting("sessions", false);
      if (allowed && shown.scope) rememberSpaceConsent(shown.scope);
      shown.resolve(allowed);
      setSessionsAccess(null);
    },
    [isAccessPromptReady, reportFrameError, setConsentWaiting],
  );

  // The same semantics as the sessions decision, for each project's tickets. Settles the question
  // on screen; the next one in line opens after it.
  const settleTicketsAccess = useCallback(
    (shown: PendingTicketsAccess | null, allowed: boolean, remembered = false) => {
      const queue = ticketsQueueRef.current;
      const shownAt = ticketsShownAtRef.current;
      if (
        shown === null ||
        queue[0] !== shown ||
        latestRef.current.ticketsActive !== true ||
        !isAccessPromptReady(shownAt)
      )
        return;
      queue.shift();
      const pending = shown;
      if (!allowed) {
        reportFrameError("consent_declined", "tickets_read");
        if (!remembered) ticketsAccessByProjectRef.current.delete(pending.projectId);
      }
      if (allowed && pending.scope) rememberSpaceConsent(pending.scope);
      pending.resolve(allowed);
      showNextTicketsAccess();
    },
    [isAccessPromptReady, reportFrameError, showNextTicketsAccess],
  );
  // Later clicks of a multi-click still belong to the previous question.
  const answerAccess = <Prompt extends PendingConfirmation>(
    settle: (shown: Prompt | null, allowed: boolean, remembered?: boolean) => void,
    shown: Prompt | null,
    event: { detail: number },
    allowed: boolean,
  ) => {
    if (event.detail > 1) return;
    settle(shown, allowed, !allowed);
  };

  const connect = useCallback(
    (frameWindow: Window) => {
      // A page that starts while parked would have its first reads refused, and nothing asks
      // again: it is not kept, and the viewer's return starts a fresh one.
      if (parkedRef.current) {
        onStoppedRef.current?.();
        return;
      }
      handshakeDoneRef.current = true;
      // A new document starts without the answer UI the last one opened.
      closePendingInput();
      bridgeRef.current?.dispose();
      const latest = latestRef.current;
      const context: SpaceInitContext = {
        protocol: SPACE_PROTOCOL_VERSION,
        hidden: frameOffScreen(parkedRef.current, latest.ticketsActive),
        theme: currentSpaceTheme(),
        app: { id: latest.app.id, name: latest.app.name },
        revisionId: latest.content.revision_id,
        // Space code never learns who the viewer is: the server's space-scoped ID and a real
        // name only, never the login or email (an older server's principal ID, and no name).
        viewer: preview
          ? { id: "preview", displayName: "Preview" }
          : {
              id: latest.content.viewer?.id ?? latest.app.viewer_principal_id ?? "viewer",
              displayName: latest.content.viewer?.display_name ?? null,
            },
        capabilities: grantedCapabilities(latest.content),
        permissions: {
          writeData: latest.app.permissions.write_data,
          // Anyone who can open the space keeps their own records of its viewer collections.
          writeOwnData:
            latest.app.permissions.write_data ||
            Object.keys(latest.content.collection_scopes ?? {}).length > 0,
          publish: latest.app.permissions.publish,
        },
        colorScheme: latest.colorScheme === "dark" ? "dark" : "light",
        ...(preview ? { preview: true } : {}),
      };
      // A preview has no project; its ticket calls are refused like any unbound space.
      const ticketsBoundTo = preview ? undefined : latest.ticketsProject;
      // The frame learns only that tickets can be read here, and only with the capability: project
      // IDs and names stay in the host, since any frame code can read this context.
      const ticketsCapable = !preview && context.capabilities.includes("tickets.read");
      if (ticketsBoundTo && ticketsCapable) {
        context.ticketsAvailable = true;
      }
      if (ticketsCapable) {
        context.ticketProjectsAvailable = true;
      }
      // A preview's data is in memory and a different one each time, so it is never kept.
      const watchCache = preview
        ? undefined
        : {
            cache: spaceWatchCache,
            context: {
              origin: window.location.origin,
              viewerId: context.viewer.id,
              appId: context.app.id,
              revisionId: context.revisionId,
              capabilities: context.capabilities,
              permissions: context.permissions,
              sessionId: latest.sessionId ?? null,
            },
          };
      const cachedReads =
        watchCache?.cache.readsFor(watchCache.context, SPACE_CACHED_READS_MAX_BYTES) ?? [];
      const channel = new MessageChannel();
      bridgeRef.current = startSpaceBridge({
        port: channel.port1,
        context: cachedReads.length > 0 ? { ...context, cachedReads } : context,
        watchCache,
        // The push subscription covers each collection the frame watches, so it can reconcile it.
        onWatchRead: (collection, limit) => pushRef.current?.watchCollection(collection, limit),
        callRpc: (method: SpaceMethod, params: Record<string, unknown>, signal: AbortSignal) =>
          preview
            ? previewRpc(method, params)
            : callSpaceRpc(
                latest.app.id,
                {
                  protocol: 1,
                  request_id: randomUUID(),
                  revision_id: latest.content.revision_id,
                  method,
                  params,
                },
                signal,
              ),
        openPage: preview ? undefined : openPage,
        requestAction: preview ? undefined : requestAction,
        // A preview has no actions to follow.
        actionProgress: preview ? async () => [] : actionProgress,
        onSelection: preview ? undefined : showSelection,
        listSessions: preview ? undefined : listSessions,
        tickets: preview
          ? undefined
          : {
              read: async (request, signal) => {
                // A call names its project, or reads the Home project the space is shown in.
                const home = latestRef.current.ticketsProject;
                const projectId = request.projectId ?? home?.id;
                if (projectId === undefined) {
                  throw new BridgeError(
                    "UNSUPPORTED",
                    "Name a project with tickets.forProject(projectId), or open this space as a project's Home.",
                  );
                }
                // A frame parked off screen reads nothing; a Home frame also waits for its Home tab.
                const hidden = () => parkedRef.current || !latestRef.current.ticketsActive;
                if (hidden()) throw ticketsHiddenError(home !== undefined);
                const homeName =
                  home !== undefined && projectId === home.id ? home.name : undefined;
                if (!(await askTicketsAccess(projectId, homeName, signal))) {
                  throw ticketsDeclinedError();
                }
                // The viewer may have left Home, or the call ended, while the prompt was open.
                if (hidden()) throw ticketsHiddenError(home !== undefined);
                signal.throwIfAborted();
                // The project is in the scope; leaving it out of the request keeps one shared read
                // for the Home project however it was named.
                const { projectId: _named, ...read } = request;
                try {
                  return await ticketReader.read(
                    // Read when asked: the viewer's identity can resolve after the frame connects.
                    { projectId, viewerId: latestRef.current.ticketsViewerId },
                    read,
                    signal,
                  );
                } catch (error) {
                  // Access to a named project can end after it was allowed; that refusal reads as
                  // the declined prompt does, as before the Allow.
                  if (
                    homeName === undefined &&
                    error instanceof ApiError &&
                    (error.status === 403 || error.status === 404)
                  ) {
                    throw ticketsDeclinedError();
                  }
                  throw error;
                }
              },
            },
        pendingInput: preview ? undefined : { read: readPendingInput, show: showPendingInput },
        onRevisionChanged: () => {
          reportFrameError("revision_changed", "REVISION_CHANGED");
          latestRef.current.onRevisionChanged();
        },
        onRpcFailed: (code) =>
          reportFrameError("rpc_failed", SPACE_ERROR_CODES.has(code) ? code : "other"),
        onClosed: (reason) => {
          if (reason === "protocol_violations") {
            setClosedReason("protocol_violations");
            reportFrameError("protocol_violations", "protocol_violations");
          }
        },
      });
      // Push delivers this space's changes once live. Until then, or with no owner key, the frame polls.
      pushRef.current?.release();
      pushRef.current = preview
        ? null
        : subscribeSpacePush(
            latest.app.id,
            {
              revisionId: latest.content.revision_id,
              hidden: frameOffScreen(parkedRef.current, latest.ticketsActive) || documentHidden(),
            },
            {
              onFrame: (frame) => {
                const bridge = bridgeRef.current;
                if (!bridge) return;
                if (frame.kind === "snapshot") {
                  bridge.deliverSnapshot(frame.collections, frame.partial);
                } else if (frame.kind === "changed") {
                  bridge.deliverChanges(Object.keys(frame.changed), false, frame.changed);
                } else if (frame.kind === "resync") {
                  bridge.deliverChanges([], true);
                }
              },
              onLive: (live) => bridgeRef.current?.setPushLive(live),
            },
          );
      onStartedRef.current?.();
      // The context carries the same visibility; this keeps the polls waiting while it is off screen.
      bridgeRef.current.setHidden(frameOffScreen(parkedRef.current, latest.ticketsActive));
      if (!preview) {
        bridgeRef.current.setAgentStarting(spaceSessionStarting(latest.app.id));
        noteSpaceFrameConnected(latest.app.id);
      }
      frameWindow.postMessage(
        { type: SPACE_CONNECT_MESSAGE_TYPE, frameId: mount.frameId, nonce: mount.nonce },
        // The frame's origin is opaque; the nonce and the transferred port are the boundary.
        "*",
        [channel.port2],
      );
    },
    [
      actionProgress,
      closePendingInput,
      listSessions,
      mount,
      openPage,
      preview,
      previewRpc,
      readPendingInput,
      reportFrameError,
      requestAction,
      showPendingInput,
      showSelection,
      ticketReader,
      askTicketsAccess,
    ],
  );

  // The frame is leaving its page: stop its bridge and show why, before its document goes.
  const stopLeavingFrame = useCallback(() => {
    bridgeRef.current?.dispose();
    bridgeRef.current = null;
    pushRef.current?.release();
    pushRef.current = null;
    // A reloaded space asks again before it reads the viewer's sessions or tickets.
    sessionsAccessRef.current = null;
    pendingSessionsAccessRef.current = null;
    sessionsShownAtRef.current = null;
    setSessionsAccess(null);
    ticketsQueueRef.current = [];
    ticketsAccessByProjectRef.current.clear();
    ticketsAskedProjectsRef.current.clear();
    ticketsShownAtRef.current = null;
    setTicketsAccess(null);
    consentWaitsRef.current.clear();
    closePendingInput();
    setClosedReason("navigated");
  }, [closePendingInput]);

  const handleFrameMessage = useCallback(
    (data: unknown) => {
      if (isLeavingFor(data, mount.frameId, mount.nonce)) {
        stopLeavingFrame();
        return;
      }
      if (isFrameErrorReportFor(data, mount)) {
        // Only enumerated values pass; the reporter checks them and the throttle.
        if (!preview && !parkedRef.current) reporterRef.current?.report(data.category, data.detail);
        return;
      }
      if (handshakeDoneRef.current || !isHelloFor(data, mount.frameId, mount.nonce)) {
        return;
      }
      const frameWindow = frameWindowRef.current;
      if (!frameWindow) {
        pendingHelloRef.current = data;
        return;
      }
      pendingHelloRef.current = undefined;
      connect(frameWindow);
    },
    [connect, mount, preview, stopLeavingFrame],
  );

  const handleFrameLoad = useCallback(
    (frameWindow: Window) => {
      frameWindowRef.current = frameWindow;
      loadsRef.current += 1;
      if (loadsRef.current > 1) {
        // The document reloaded or navigated away without sending its leave notice first.
        // Stop the frame and say so rather than reload it quietly.
        stopLeavingFrame();
        return;
      }
      if (pendingHelloRef.current !== undefined) {
        handleFrameMessage(pendingHelloRef.current);
      }
    },
    [handleFrameMessage, stopLeavingFrame],
  );

  // The frame shows its actions as waiting while the viewer's space session is being created.
  const appId = app.id;
  useEffect(() => {
    if (preview) return undefined;
    return onSpaceSessionStarting((startedFor, starting) => {
      if (startedFor === appId) bridgeRef.current?.setAgentStarting(starting);
    });
  }, [appId, preview]);

  // A new mount is a new document: start its handshake from scratch, with its own reports.
  useEffect(() => {
    handshakeDoneRef.current = false;
    loadsRef.current = 0;
    frameWindowRef.current = HostFrame ? null : (iframeRef.current?.contentWindow ?? null);
    pendingHelloRef.current = undefined;
    // A preview's frame reports nothing: its space is a template's, not a viewer's.
    reporterRef.current = preview
      ? null
      : createFrameErrorReporter({
          send: ({ category, detail }) => {
            void reportSpaceFrameError(latestRef.current.app.id, {
              category,
              ...(detail !== undefined ? { detail } : {}),
            }).catch(() => undefined);
          },
        });
  }, [HostFrame, mount, preview]);

  // A document whose hello never arrives within the connect budget: its SDK did not connect. An
  // opening screen waiting on the frame gives way (see `beginSpaceOpening`); a later hello still
  // completes a handoff, which only a failed start ends.
  useEffect(() => {
    if (preview) return undefined;
    const timer = window.setTimeout(() => {
      if (handshakeDoneRef.current) return;
      reportFrameError("connect_timeout");
      noteSpaceFrameTimedOut(latestRef.current.app.id);
      onStoppedRef.current?.();
    }, SPACE_LIMITS.connectTimeoutMs);
    return () => window.clearTimeout(timer);
  }, [mount, preview, reportFrameError]);

  // The default frame's messages; a host frame reports its own through `onMessage`.
  useEffect(() => {
    if (HostFrame) {
      return undefined;
    }
    const onMessage = (event: MessageEvent) => {
      const frameWindow = iframeRef.current?.contentWindow;
      if (!frameWindow || event.source !== frameWindow) {
        return;
      }
      frameWindowRef.current = frameWindow;
      handleFrameMessage(event.data);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [HostFrame, handleFrameMessage]);

  useEffect(
    () => () => {
      frameWindowRef.current = null;
      pendingHelloRef.current = undefined;
      bridgeRef.current?.dispose();
      bridgeRef.current = null;
      pushRef.current?.release();
      pushRef.current = null;
    },
    [],
  );

  // Off-screen frames pause SDK polls; parked frames also refuse calls.
  const offScreen = frameOffScreen(parked, ticketsActive);
  useEffect(() => {
    bridgeRef.current?.setHidden(offScreen);
    pushRef.current?.setHidden(offScreen || documentHidden());
  }, [offScreen]);
  // A backgrounded tab parks the update socket as an off-screen frame does.
  useEffect(() => {
    const onVisibilityChange = () => pushRef.current?.setHidden(offScreen || documentHidden());
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, [offScreen]);
  // Parked, the frame's polls wait and what it showed over the page closes. Shown again while
  // connected, it counts as a frame of its space coming up, for a page waiting for one.
  const wasParkedRef = useRef(parked);
  useEffect(() => {
    const wasParked = wasParkedRef.current;
    wasParkedRef.current = parked;
    bridgeRef.current?.setParked(parked);
    if (parked) {
      leavingRef.current.abort();
      leavingRef.current = new AbortController();
      setSelection(null);
      setAutomationDraft(null);
      closePendingInput();
    } else if (wasParked && !preview && bridgeRef.current !== null) {
      noteSpaceFrameConnected(latestRef.current.app.id);
    }
  }, [parked, preview, closePendingInput]);
  useEffect(() => {
    if (closedReason !== null) onStoppedRef.current?.();
  }, [closedReason]);

  const title = `Space: ${app.name}`;
  return (
    <div
      className={cn(
        "relative flex min-h-[480px] flex-1 flex-col",
        commentsStacked && "max-md:min-h-0",
      )}
    >
      {sessionId !== undefined && !preview && !parked && (
        <SpaceComposerPopover spaceId={app.id} sessionId={sessionId} areaRef={frameHostRef} />
      )}
      {sessionId === undefined && hostedComposer !== undefined && !preview && !parked && (
        <HostedSpaceComposerPopover
          spaceId={app.id}
          areaRef={frameHostRef}
          Composer={hostedComposer}
          active={ticketsActive !== false}
        />
      )}
      {/* A parked frame fetches nothing: its sessions' prompts load again once it shows. */}
      {pendingInputActive && !preview && !parked && sidebar && (
        <PendingApprovalsSource rows={sidebar.serverInboxRows} onChange={setPendingApprovals} />
      )}
      {shownPendingInput && (
        <ShownPendingInputPopover
          spaceName={app.name}
          shown={shownPendingInput}
          rows={pendingRows}
          target={shownTarget}
          failed={pendingApprovals.failed}
          snapshotVersionKey={snapshotVersionKey}
          areaRef={frameHostRef}
          onClose={closePendingInput}
        />
      )}
      {/* The selection actions render in a portal; this announces them for screen readers. */}
      <div role="status" className="sr-only">
        {selectionAnnouncement}
      </div>
      {popupPosition && (
        <SelectionPopupActions
          position={popupPosition}
          onReply={() => quoteSelection("reply")}
          onAskInSideChat={() => quoteSelection("side_chat")}
          onAddComment={onAddComment && selection ? () => onAddComment(selection) : undefined}
          note={
            selection !== null && selection.text.length >= SELECTION_TEXT_LIMIT
              ? "Quoted up to 4,000 characters; the end of a longer selection is left out."
              : undefined
          }
        />
      )}
      {closedReason === "protocol_violations" && (
        <Alert>
          <AlertTitle>Omnigent stopped answering this space</AlertTitle>
          <AlertDescription>
            It sent too many invalid requests. Reload the page to try again.
          </AlertDescription>
        </Alert>
      )}
      {closedReason === "navigated" && (
        <Alert>
          <AlertTitle>This space tried to leave its page, so Omnigent stopped it</AlertTitle>
          <AlertDescription>
            <p>
              Leaving its page can send what the space could read to another site. Ask its session
              to fix the page if you didn’t expect this.
            </p>
            <Button
              size="sm"
              variant="outline"
              className="mt-2"
              onClick={() => {
                setClosedReason(null);
                setMount(newMount());
              }}
            >
              Reload space
            </Button>
          </AlertDescription>
        </Alert>
      )}
      {/* Focus moves here after an action or navigation, so the next one needs a new click. */}
      <div ref={frameHostRef} tabIndex={-1} className="flex min-h-0 flex-1 flex-col outline-none">
        {closedReason !== "navigated" &&
          (HostFrame ? (
            <HostFrame
              key={mount.nonce}
              htmlContent={htmlContent}
              contentSecurityPolicy={SPACE_CONTENT_SECURITY_POLICY}
              title={title}
              frameId={mount.frameId}
              onMessage={handleFrameMessage}
              onLoad={handleFrameLoad}
            />
          ) : (
            <iframe
              key={mount.nonce}
              ref={iframeRef}
              id={mount.frameId}
              title={title}
              // A preview's frame is not a tab stop, so Tab moves on from the dialog's controls.
              tabIndex={preview ? -1 : undefined}
              sandbox={SPACE_FRAME_SANDBOX}
              allow=""
              referrerPolicy="no-referrer"
              srcDoc={hostDocument}
              onLoad={(event) => {
                const frameWindow = event.currentTarget.contentWindow;
                if (frameWindow) {
                  handleFrameLoad(frameWindow);
                }
              }}
              // The space themes itself from `client.ui.colorScheme`.
              className="min-h-0 w-full flex-1 border-0 bg-background"
            />
          ))}
      </div>
      {automationDraft && (
        <CreateSpaceAutomationDialog
          draft={automationDraft}
          onClose={() => setAutomationDraft(null)}
        />
      )}
      <Dialog
        // Away from a Home space's Home tab, or while parked, the question waits, as a session's does.
        open={shownTicketsAccess !== null}
        onOpenChange={(open) => !open && settleTicketsAccess(shownTicketsAccess, false)}
      >
        <DialogContent
          className="z-[51]"
          showCloseButton={false}
          onEscapeKeyDown={(event) => {
            if (event.repeat) event.preventDefault();
          }}
          // Pointer-down has no click count; dismiss on the overlay's click instead.
          onPointerDownOutside={(event) => event.preventDefault()}
          onOverlayClick={(event) => {
            if (event.detail > 1) return;
            settleTicketsAccess(shownTicketsAccess, false);
          }}
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            declineTicketsAccessRef.current?.focus();
          }}
        >
          <DialogClose asChild>
            <Button
              variant="ghost"
              size="icon-lg"
              className="absolute top-5 right-6 mobile-touch-target"
              aria-label="Not now"
              componentId="spaces.tickets_access.not_now"
              onClick={(event) => {
                if (event.detail > 1) event.preventDefault();
              }}
            >
              <XIcon className="size-5 text-muted-foreground" />
            </Button>
          </DialogClose>
          <DialogHeader>
            <DialogTitle>Let this space read this project’s tickets?</DialogTitle>
            <DialogDescription>
              {app.name} wants to read the tickets of {ticketsAccess?.projectName ?? "this project"}{" "}
              while this page is open, with your access to that project: each ticket’s title, stage,
              and whether it needs your input or is yours. The people this space is shared with may
              be able to see what it reads: its code could save ticket details where they can see
              them, or send them out of Omnigent. Whether you allow this or not, space code can also
              send out records and other data it reads. If you allow it, Omnigent remembers that in
              this browser. In a space you own, that also covers new versions published by people
              who can edit it; in anyone else’s, a new version asks again.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              ref={declineTicketsAccessRef}
              variant="outline"
              className="mobile-touch-target"
              componentId="spaces.tickets_access.decline"
              onClick={(event) =>
                answerAccess(settleTicketsAccess, shownTicketsAccess, event, false)
              }
            >
              Don’t allow
            </Button>
            <Button
              className="mobile-touch-target"
              componentId="spaces.tickets_access.allow"
              onClick={(event) =>
                answerAccess(settleTicketsAccess, shownTicketsAccess, event, true)
              }
            >
              Allow
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog
        // A parked frame's question waits, still open, for the viewer to come back to it.
        open={shownSessionsAccess !== null}
        onOpenChange={(open) => !open && settleSessionsAccess(shownSessionsAccess, false)}
      >
        <DialogContent
          // Stay above DialogOverlay (z-50) if reopened while the close animation is still mounted.
          className="z-[51]"
          showCloseButton={false}
          onEscapeKeyDown={(event) => {
            if (event.repeat) event.preventDefault();
          }}
          // Pointer-down has no click count; dismiss on the overlay's click instead.
          onPointerDownOutside={(event) => event.preventDefault()}
          onOverlayClick={(event) => {
            if (event.detail > 1) return;
            settleSessionsAccess(shownSessionsAccess, false);
          }}
          onOpenAutoFocus={(event) => {
            event.preventDefault();
            declineSessionsAccessRef.current?.focus();
          }}
        >
          <DialogClose asChild>
            <Button
              variant="ghost"
              size="icon-lg"
              className="absolute top-5 right-6 mobile-touch-target"
              aria-label="Not now"
              componentId="spaces.sessions_access.not_now"
              onClick={(event) => {
                if (event.detail > 1) event.preventDefault();
              }}
            >
              <XIcon className="size-5 text-muted-foreground" />
            </Button>
          </DialogClose>
          <DialogHeader>
            <DialogTitle>Let this space see your sessions?</DialogTitle>
            <DialogDescription>
              {app.name} wants to see the titles, status and activity details (agent, times, whether
              they are working) of your Omnigent sessions while this page is open, and which
              sessions your Inbox lists as waiting for your answer, including any shared with you
              there. Its code could save them where other people with access to this space can see
              them, or send them out of Omnigent. Whether you allow this or not, space code can also
              send out records and other data it reads. If you allow it, Omnigent remembers that in
              this browser. In a space you own, that also covers new versions published by people
              who can edit it; in anyone else’s, a new version asks again.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              ref={declineSessionsAccessRef}
              variant="outline"
              className="mobile-touch-target"
              componentId="spaces.sessions_access.decline"
              onClick={(event) =>
                answerAccess(settleSessionsAccess, shownSessionsAccess, event, false)
              }
            >
              Don’t allow
            </Button>
            <Button
              className="mobile-touch-target"
              componentId="spaces.sessions_access.allow"
              onClick={(event) =>
                answerAccess(settleSessionsAccess, shownSessionsAccess, event, true)
              }
            >
              Allow
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/** The answer UI for the session the frame named, with its title and waiting prompts. */
function ShownPendingInputPopover({
  spaceName,
  shown,
  rows,
  target,
  failed,
  snapshotVersionKey,
  areaRef,
  onClose,
}: {
  spaceName: string;
  shown: ShownPendingInput;
  rows: Conversation[];
  /** Where the session's own waiting prompts are: its row, or the parent row mirroring them. */
  target: PendingInputTarget | undefined;
  /** The rows whose snapshots failed to load. */
  failed: readonly string[];
  snapshotVersionKey: string;
  areaRef: RefObject<HTMLElement | null>;
  onClose: (returnFocus: boolean) => void;
}) {
  // A child session is titled by the row that mirrors its prompts.
  const row =
    rows.find((candidate) => candidate.id === shown.sessionId) ??
    rows.find((candidate) => candidate.id === target?.rowId);
  return (
    <SpacePendingInputPopover
      key={shown.token}
      spaceName={spaceName}
      title={row ? pendingInputSessionTitle(row) : "Session"}
      items={[...(target?.items ?? [])]}
      failed={failed.includes(target?.rowId ?? shown.sessionId)}
      snapshotVersionKey={snapshotVersionKey}
      anchor={shown.rect}
      areaRef={areaRef}
      onClose={onClose}
    />
  );
}
