// xterm.js view bridged to an agent's tmux session over a WebSocket.
//
// The xterm + WebSocket lifecycle lives in `TerminalSession` (plain
// JS, outside React). This component is a thin shell: a callback ref
// constructs the session when its container node attaches, and a
// layout effect disposes it on unmount (React 18 never calls a ref's
// returned cleanup).

import { QueryClientContext } from "@tanstack/react-query";
import { Loader2Icon } from "lucide-react";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useTerminalSurfaceColors } from "@/components/theme/useTerminalIsDark";
import { useTouchClient } from "@/hooks/useTouchClient";
import { useTerminalExtraKeysVisibility } from "@/hooks/useTerminalExtraKeysVisibility";
import { Button } from "@/components/ui/button";
import { FileDropOverlay } from "@/components/FileDropOverlay";
import { FindBar } from "@/components/FindBar";
import { toast } from "sonner";
import {
  isTerminalClipboardWritePending,
  queueTerminalClipboardWrite,
} from "@/lib/terminalClipboardWriter";
import {
  getOmnigentServerIdentity,
  isDatabricksWorkspace,
  isHostRoutingEnabled,
  resolveWebSocketUrl,
} from "@/lib/host";
import {
  canRememberTerminalClipboardPreference,
  readTerminalClipboardPreference,
  subscribeTerminalClipboardPreference,
  writeTerminalClipboardPreference,
  type TerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import { subscribeCodeFont } from "@/lib/codeFontPreferences";
import { resolveSessionHost } from "@/lib/identity";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useDesktopHostId, useDesktopHostIdRead } from "@/lib/desktopHostId";
import {
  TERMINAL_FILE_DROP_LABEL,
  TERMINAL_FILE_SEND_DROP_LABEL,
  TERMINAL_LOCAL_PATH_DROP_LABEL,
} from "@/lib/terminalFileInput";
import { sendTerminalFile } from "@/lib/terminalFilesApi";
import { hasTerminalLocalPathsBridge } from "@/lib/nativeBridge";
import { terminalLocalPathsAvailable } from "@/lib/terminalLocalPaths";
import { type TerminalDropTarget, useTerminalFileInput } from "./useTerminalFileInput";
import { useTerminalFind } from "./useTerminalFind";
import {
  fetchWorkspaceFileExists,
  useWorkspaceServeable,
  type WorkspaceAvailability,
} from "@/hooks/useWorkspaceChangedFiles";
import {
  useFileViewer,
  useFileViewerConversationId,
  useWorkspacePaths,
} from "@/shell/FileViewerContext";
import { CLAUDE_TERMINAL_ID, registerClaudeDraftTerminal } from "@/lib/claudeTerminalDraft";
import { ShellCommandDraftContext } from "@/shell/ShellCommandContext";
import {
  isTerminalLaunching,
  resolveInitialAttachUrl,
  subscribeTerminalLaunches,
  terminalLaunchMode,
  watchDirectUpgrade,
  withAttachParams,
} from "@/lib/terminals";
import { getSessionHost, markHostKeyless, isHostKeyless } from "@/lib/sessionHost";
import { noteTerminalInput } from "@/lib/terminalInputTimes";
import {
  TerminalClipboardPrompt,
  type TerminalClipboardDecision,
  type TerminalClipboardPromptReason,
} from "./TerminalClipboardPrompt";
import { TerminalKeyBar } from "./TerminalKeyBar";
import {
  type ConnectionState,
  type TerminalActivityListener,
  type TerminalInputListener,
  applyTerminalCopy,
  isUnexpectedTerminalClose,
  resolveTerminalWorkspaceFileCitation,
  resolveTerminalWorkspaceFileLink,
  TerminalSession,
  type TerminalTouchKey,
  type TerminalWorkspaceFileTarget,
  WS_CLOSE_WRONG_REPLICA,
} from "./TerminalSession";
import type { TerminalFilePathLinks } from "./TerminalLinkProvider";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { TerminalExtraKeys, type ExtraKeysTarget } from "./TerminalExtraKeys";

/**
 * Backoff schedule for automatic re-attach after a transport-level
 * close ({@link isUnexpectedTerminalClose}). One entry per attempt;
 * when the schedule is exhausted the closed overlay stays up and the
 * user falls back to a manual refresh / resume.
 *
 * The cumulative budget must outlast a server outage so a terminal
 * watched through one recovers on its own instead of dead-ending while
 * the backend is still coming back. The fast ramp covers the common
 * case — a Databricks Apps redeploy reroutes the ingress in ~20-25s —
 * and the schedule then holds at 30s for several minutes so a slow
 * redeploy, a stuck rollout, or a longer infra blip still self-heals
 * rather than stranding the user on a manual refresh. ~5 min total.
 * (A backgrounded tab also re-dials with a fresh budget on the
 * visibilitychange reveal, so this budget is really about a foreground
 * terminal the user is actively watching.)
 *
 * Exported for direct unit testing (fake timers advance through it).
 */
export const RECONNECT_BACKOFF_MS = [
  // Fast ramp: recover promptly from the common ~20-25s redeploy.
  500, 1000, 2000, 4000, 8000, 15000,
  // Then hold at 30s for the rest of a ~5-minute budget, so a longer
  // outage still auto-recovers at a calm cadence instead of dead-ending.
  30000, 30000, 30000, 30000, 30000, 30000, 30000, 30000, 30000,
] as const;

/**
 * A connection that stayed open at least this long before dropping is
 * treated as a fresh outage: the retry budget resets. Without this, a
 * terminal that reconnects fine but drops again hours later (another
 * background-tab freeze) would eventually exhaust the budget; with a
 * plain reset-on-connect, a connect→drop hot loop would retry forever.
 */
export const RECONNECT_STABLE_MS = 30_000;

/** Closes an attach can get when it arrives before its shell exists. */
const LAUNCH_REFUSAL_CODES: ReadonlySet<number> = new Set([4404, 4500]);

function isReconnectableTerminalClose(code: number): boolean {
  return (
    isUnexpectedTerminalClose(code) || (code === WS_CLOSE_WRONG_REPLICA && !isDatabricksWorkspace())
  );
}

interface TerminalClipboardRequest {
  scope: string;
  epoch: number;
  generation: number;
  text: string;
  source: "terminal" | "selection";
}

interface TerminalViewProps {
  /** Session/conversation identifier, e.g. ``"conv_abc123"``. */
  sessionId: string;
  /** Opaque terminal resource id, e.g. ``"terminal_bash_s1"``. */
  terminalId: string;
  /** If true, drops keyboard input and runs ``tmux attach -r``. */
  readOnly?: boolean;
  /**
   * Called on every connection-state transition so parents can reflect
   * the terminal's live status. Uses a ref internally so changing the
   * callback never recreates the WebSocket session. Called with ``null``
   * on unmount so callers can clear stale bridge state.
   */
  onStateChange?: (state: ConnectionState | null) => void;
  /**
   * Called when output arrives from the terminal bridge. Best-effort
   * activity signal for UI chrome; idle is inferred by the parent.
   */
  onActivity?: TerminalActivityListener;
  /** Called when keyboard input is sent to the terminal. */
  onInput?: TerminalInputListener;
  /** Optional action shown beside the closed-bridge message. */
  onResume?: () => void | Promise<void>;
  /**
   * What that action resumes, named in its label and errors: "sandbox" when
   * the sandbox itself is offline.
   */
  resumeTarget?: "session" | "sandbox";
  /** Whether the optional resume action is currently in flight. */
  resumePending?: boolean;
  /** When provided, the parent increments this after successful recovery to redial a closed bridge. */
  resumeGeneration?: number;
  /**
   * False while the surface is mounted but hidden (a pre-warmed attach
   * kept alive behind the chat view). The session stays connected either
   * way; on the hidden→visible edge the terminal takes keyboard focus —
   * the WS-open auto-focus is a browser no-op on a hidden element.
   * Default true.
   */
  active?: boolean;
  /**
   * Whether the terminal is on screen, holding the keyboard or not: a split's other panes
   * are shown but not active. Defaults to ``active``.
   */
  shown?: boolean;
  /** Whether a file dropped on the terminal is taken, as on a grid's unselected cell. Defaults to ``shown``. */
  takesDrops?: boolean;
  /**
   * Whether the terminal grabs keyboard focus when its WS connects. Defaults
   * to ``active`` — a foreground surface claims the keyboard as it comes up.
   * The workspace-rail shell overrides this to false so a shell restored on a
   * session switch connects in the background without yanking focus off the
   * chat composer; it stays fully interactive (clipboard, reconnect) either
   * way. It still grabs focus on the reveal edge and on an explicit open.
   */
  focusOnConnect?: boolean;
  /**
   * Loopback attach URL advertised by the session's runner (from the
   * terminal resource's ``metadata.direct_attach_url``). When set, each
   * connection attempt probes it first and uses it if the listener
   * answers — a browser on the runner's machine then attaches with zero
   * relay legs. Unreachable or absent falls back to the relay URL; the
   * page URL and all HTTP traffic are unaffected either way.
   */
  directAttachUrl?: string;
}

/** Whether a session's host is this computer: null while the desktop shell hasn't said yet. */
function hostIsThisMachine(
  sessionHostId: string | null,
  desktopHostId: string | null | undefined,
): boolean | null {
  // A session with no host is never this computer's to type paths for.
  if (sessionHostId === null) return false;
  if (desktopHostId === undefined) return null;
  return sessionHostId === desktopHostId;
}

/** The drop cue's label: what a drop on this terminal does. */
function terminalDropLabel(takesNoDrop: boolean, typesLocalPaths: boolean): string {
  if (takesNoDrop) return TERMINAL_FILE_DROP_LABEL;
  if (typesLocalPaths) return TERMINAL_LOCAL_PATH_DROP_LABEL;
  return TERMINAL_FILE_SEND_DROP_LABEL;
}

export function TerminalView({
  sessionId,
  terminalId,
  readOnly = false,
  onStateChange,
  onActivity,
  onInput,
  onResume,
  resumeTarget = "session",
  resumePending = false,
  resumeGeneration,
  active = true,
  shown = active,
  takesDrops = shown,
  focusOnConnect = active,
  directAttachUrl,
}: TerminalViewProps) {
  const openFile = useFileViewer();
  const workspacePaths = useWorkspacePaths();
  const fileViewerConversationId = useFileViewerConversationId();
  const queryClient = useContext(QueryClientContext);
  const availability: WorkspaceAvailability = {
    serveable: useWorkspaceServeable(fileViewerConversationId),
    runnerOnline: useSessionRunnerOnline(fileViewerConversationId),
  };
  const fileLinkRef = useRef({
    openFile,
    queryClient,
    conversationId: fileViewerConversationId,
    availability,
    ...workspacePaths,
  });
  fileLinkRef.current = {
    openFile,
    queryClient,
    conversationId: fileViewerConversationId,
    availability,
    ...workspacePaths,
  };
  const openFileTarget = useCallback((target: TerminalWorkspaceFileTarget) => {
    const current = fileLinkRef.current;
    if (current.openFile === null) return;
    if (target.line === null) current.openFile(target.path);
    else {
      const { line, endLine } = target;
      current.openFile(target.path, { line, ...(endLine ? { endLine } : {}) });
    }
  }, []);
  const notifyFileLink = useCallback(
    (uri: string): boolean => {
      const current = fileLinkRef.current;
      if (current.openFile === null) return false;
      const target = resolveTerminalWorkspaceFileLink(uri, current.root, current.home);
      if (target === null) return false;
      openFileTarget(target);
      return true;
    },
    [openFileTarget],
  );
  // A printed path links only once the session's files confirm it, as chat's paths do.
  const filePathLinks = useMemo<TerminalFilePathLinks>(
    () => ({
      resolve: async (citation) => {
        const current = fileLinkRef.current;
        if (current.openFile === null || !current.queryClient || !current.conversationId) {
          return null;
        }
        const target = resolveTerminalWorkspaceFileCitation(citation, current.root, current.home);
        if (target === null) return null;
        const exists = await fetchWorkspaceFileExists(
          current.queryClient,
          current.conversationId,
          target.path,
          current.availability,
        );
        return exists ? target : null;
      },
      open: openFileTarget,
    }),
    [openFileTarget],
  );
  const [state, setState] = useState<ConnectionState>({ kind: "connecting" });
  // The connection state belongs to the session and terminal that produced it.
  // A retarget resets it during render, so no effect sees the new target paired
  // with the old target's close (a stale 4400 would mark the new host keyless).
  const connectionTarget = `${sessionId}:${terminalId}`;
  const [stateTarget, setStateTarget] = useState(connectionTarget);
  if (stateTarget !== connectionTarget) {
    setStateTarget(connectionTarget);
    setState({ kind: "connecting" });
  }
  const commandDrafts = useContext(ShellCommandDraftContext);
  const draftKey = `${sessionId}:${terminalId}`;
  const draft = commandDrafts?.drafts[draftKey];
  const pastedCommandRef = useRef<string | null>(null);
  const setDraft = commandDrafts?.setDraft;
  const [connectAttempt, setConnectAttempt] = useState(0);
  const [resumeError, setResumeError] = useState<string | null>(null);
  const clipboardServerIdentity = getOmnigentServerIdentity();
  const clipboardScope = JSON.stringify([clipboardServerIdentity, sessionId, terminalId, readOnly]);
  const [clipboardPrompt, setClipboardPrompt] = useState<
    | (TerminalClipboardRequest & {
        reason: TerminalClipboardPromptReason;
        copyFailed?: boolean;
      })
    | null
  >(null);
  const clipboardScopeRef = useRef({ scope: clipboardScope, epoch: 0 });
  // Unremembered choices apply to one mounted terminal; saved choices apply
  // to every terminal on this server in the current browser or app.
  const clipboardConsentRef = useRef<{
    scope: string;
    decision: TerminalClipboardPreference;
  }>({ scope: clipboardScope, decision: readTerminalClipboardPreference() });
  const clipboardNeedsClickRef = useRef(false);
  const clipboardRequestGenerationRef = useRef(0);
  const clipboardMountedRef = useRef(true);
  const clipboardActiveRef = useRef(active);
  const [clipboardScopeEpoch, setClipboardScopeEpoch] = useState(0);
  useLayoutEffect(() => {
    if (clipboardActiveRef.current !== active) {
      clipboardActiveRef.current = active;
      clipboardRequestGenerationRef.current += 1;
      if (!active) {
        setClipboardPrompt(null);
      }
    }
    if (clipboardScopeRef.current.scope !== clipboardScope) {
      const epoch = clipboardScopeRef.current.epoch + 1;
      clipboardScopeRef.current = { scope: clipboardScope, epoch };
      clipboardConsentRef.current = {
        scope: clipboardScope,
        decision: readTerminalClipboardPreference(),
      };
      clipboardNeedsClickRef.current = false;
      clipboardRequestGenerationRef.current += 1;
      setClipboardPrompt(null);
      setClipboardScopeEpoch(epoch);
    }
  }, [active, clipboardScope]);
  useEffect(
    () =>
      subscribeTerminalClipboardPreference((decision) => {
        const { scope, epoch } = clipboardScopeRef.current;
        const previousGeneration = clipboardRequestGenerationRef.current;
        const generation = (clipboardRequestGenerationRef.current += 1);
        clipboardConsentRef.current = { scope, decision };
        clipboardNeedsClickRef.current = false;
        // Shared grants keep waiting text visible; revocations discard it.
        const keepPendingRequest =
          decision === "allow" && clipboardMountedRef.current && clipboardActiveRef.current;
        setClipboardPrompt((current) =>
          keepPendingRequest &&
          current?.scope === scope &&
          current.epoch === epoch &&
          current.generation === previousGeneration
            ? {
                ...current,
                generation,
                reason: current.reason === "consent" ? "permission" : current.reason,
              }
            : null,
        );
      }),
    [clipboardServerIdentity],
  );
  // True between an unexpected close and the re-dial it scheduled, so
  // the overlay reads "Reconnecting…" instead of the dead-end
  // "Bridge closed" message during automatic recovery.
  const [reconnectPending, setReconnectPending] = useState(false);
  // Consecutive re-dial attempts in the current outage. A ref, not
  // state: it only feeds the scheduling effect, never the render.
  const reconnectAttemptsRef = useRef(0);
  // Whether the current attach was dialed while its shell's create was in
  // flight (``await_launch``); such an attach gets one re-dial on 4404.
  const dialedDuringLaunchRef = useRef(false);
  // Epoch ms when the current connection opened, or null while down.
  // Lets the close handler tell "stable connection finally dropped"
  // (reset the budget) from "re-dial died straight away" (burn it).
  const connectedAtRef = useRef<number | null>(null);
  // A Settings or theme change re-themes a live terminal through the setTheme effect below.
  const { isDark, colors: terminalColors } = useTerminalSurfaceColors();
  const terminalBackground = terminalColors.background;
  // Stable ref so the theme-update effect can reach the live session
  // without adding isDark to the attachSession deps (which would
  // reconnect the WebSocket on every theme change).
  const isDarkRef = useRef(isDark);
  isDarkRef.current = isDark;
  const terminalColorsRef = useRef(terminalColors);
  terminalColorsRef.current = terminalColors;
  const sessionRef = useRef<TerminalSession | null>(null);
  // Extra-keys row (touch devices). The row keeps its sticky-modifier rewrite
  // here so a re-dialed session inherits it; the target resolves the live
  // session at event time, so it is created once and never re-renders the row.
  const showExtraKeys = useTerminalExtraKeysVisibility(readOnly);
  const extraKeysTransformRef = useRef<((data: string) => string) | null>(null);
  const [extraKeysTarget] = useState<ExtraKeysTarget>(() => ({
    send: (data) => sessionRef.current?.sendUserInput(data),
    focus: () => sessionRef.current?.focus(),
    applicationCursor: () => sessionRef.current?.applicationCursorKeys() ?? false,
    setTransform: (fn) => {
      extraKeysTransformRef.current = fn;
      sessionRef.current?.setInputTransform(fn);
    },
  }));
  // Stable refs so callback prop changes never recreate the WS session.
  const onStateChangeRef = useRef(onStateChange);
  onStateChangeRef.current = onStateChange;
  const onActivityRef = useRef(onActivity);
  onActivityRef.current = onActivity;
  const onInputRef = useRef(onInput);
  onInputRef.current = onInput;
  const activeRef = useRef(active);
  activeRef.current = active;
  const takesDropsRef = useRef(takesDrops);
  takesDropsRef.current = takesDrops;
  const focusOnConnectRef = useRef(focusOnConnect);
  focusOnConnectRef.current = focusOnConnect;
  useEffect(() => {
    if (draft === undefined || !setDraft || !active || readOnly) return;
    if (state.kind === "closed" || state.kind === "error") {
      setDraft(draftKey, null);
      return;
    }
    const session = sessionRef.current;
    if (state.kind !== "connected" || !session || pastedCommandRef.current === draftKey) return;
    return session.pasteCommand(
      draft,
      (error) => {
        pastedCommandRef.current = draftKey;
        setDraft(draftKey, null);
        if (error) toast.error(error);
        else session.focus();
      },
      { submit: true },
    );
  }, [draft, draftKey, setDraft, active, readOnly, state.kind]);
  useEffect(() => {
    const session = sessionRef.current;
    if (readOnly || terminalId !== CLAUDE_TERMINAL_ID || state.kind !== "connected" || !session) {
      return;
    }
    return registerClaudeDraftTerminal(sessionId, session);
  }, [sessionId, terminalId, readOnly, state.kind]);
  // Track whether this terminal has already tried a keyless re-dial after a
  // 4400 wrong-replica close. If keyless still fails with 4400, the host is
  // genuinely unreachable — stop retrying.
  const keylessRef = useRef(false);
  // Reset this view's keyless fallback on a retarget, before the deferred attach
  // reads it. The shared host-level keyless mark is kept.
  useLayoutEffect(() => {
    keylessRef.current = false;
  }, [sessionId, terminalId]);
  // Bumped by every attach so an in-flight attach can tell it has been
  // superseded — a ref callback can re-run for the *same* node, which
  // leaves no other way to retire the previous attempt's async work.
  const attachGenerationRef = useRef(0);
  // Abort handle for the outgoing attach's direct-upgrade probe, which
  // otherwise holds a loopback socket open for its full timeout.
  const upgradeCtlRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const getFindTarget = useCallback(() => sessionRef.current, []);
  const find = useTerminalFind({
    root: rootRef,
    getTarget: getFindTarget,
    targetKey: `${connectAttempt}:${state.kind}`,
    shown,
    background: terminalBackground,
  });
  // A dropped or replaced connection closes find, so a reconnect behaves as it does with find shut.
  const dismissFindRef = useRef(find.dismiss);
  dismissFindRef.current = find.dismiss;

  useEffect(() => {
    clipboardMountedRef.current = true;
    return () => {
      clipboardMountedRef.current = false;
      clipboardRequestGenerationRef.current += 1;
    };
  }, []);

  // Stable dispatcher: updates local state and notifies the parent.
  const notifyState = useCallback((next: ConnectionState) => {
    if (next.kind === "closed" || next.kind === "error") dismissFindRef.current();
    setState(next);
    onStateChangeRef.current?.(next);
  }, []);

  const notifyActivity = useCallback(() => {
    // Terminal output: the attach reached a live shell, so a later close is
    // not a launch refusal.
    dialedDuringLaunchRef.current = false;
    onActivityRef.current?.();
  }, []);

  const notifyInput = useCallback(() => {
    onInputRef.current?.();
  }, []);

  const queueSessionClipboardCopy = useCallback(
    (request: TerminalClipboardRequest & { kind: "automatic" | "user" }) => {
      queueTerminalClipboardWrite({
        text: request.text,
        isCurrent: () =>
          clipboardMountedRef.current &&
          clipboardActiveRef.current &&
          clipboardRequestGenerationRef.current === request.generation &&
          clipboardScopeRef.current.scope === request.scope &&
          clipboardScopeRef.current.epoch === request.epoch &&
          (request.kind === "user" || clipboardConsentRef.current.decision === "allow"),
        onResult: (copied) => {
          if (copied) {
            clipboardNeedsClickRef.current = false;
            toast.success("Copied from terminal.", { duration: 1500 });
          } else {
            clipboardNeedsClickRef.current = true;
            setClipboardPrompt({
              ...request,
              reason: "browser",
              copyFailed: request.kind === "user",
            });
          }
        },
      });
    },
    [],
  );

  const notifyClipboardRequest = useCallback(
    (text: string, copyEvent?: ClipboardEvent) => {
      if (
        !clipboardMountedRef.current ||
        !clipboardActiveRef.current ||
        (readOnly && !copyEvent) ||
        clipboardScopeRef.current.scope !== clipboardScope ||
        clipboardScopeRef.current.epoch !== clipboardScopeEpoch
      ) {
        return;
      }
      const generation = (clipboardRequestGenerationRef.current += 1);
      if (clipboardConsentRef.current.scope !== clipboardScope) {
        clipboardConsentRef.current = {
          scope: clipboardScope,
          decision: readTerminalClipboardPreference(),
        };
      }
      if (clipboardConsentRef.current.decision === "block") {
        toast.info("Copying from this terminal is blocked.", {
          id: "terminal-clipboard-blocked",
          description: "Change this in Settings → General.",
        });
        return;
      }
      const source = copyEvent ? "selection" : "terminal";
      if (
        clipboardConsentRef.current.decision === "allow" &&
        copyEvent?.clipboardData &&
        !isTerminalClipboardWritePending()
      ) {
        // Keep native copy gestures independent of browser async-clipboard permissions.
        // If a write is in flight, queue below so it cannot overwrite this selection.
        setClipboardPrompt(null);
        clipboardNeedsClickRef.current = false;
        applyTerminalCopy(copyEvent, text);
        return;
      }
      if (
        clipboardConsentRef.current.decision === "allow" &&
        (copyEvent || !clipboardNeedsClickRef.current)
      ) {
        setClipboardPrompt(null);
        queueSessionClipboardCopy({
          scope: clipboardScope,
          epoch: clipboardScopeEpoch,
          generation,
          text,
          source,
          kind: "automatic",
        });
        return;
      }
      // Keep only the newest request while the prompt is open.
      setClipboardPrompt({
        scope: clipboardScope,
        epoch: clipboardScopeEpoch,
        generation,
        text,
        source,
        reason: clipboardConsentRef.current.decision === "allow" ? "browser" : "consent",
      });
    },
    [clipboardScope, clipboardScopeEpoch, queueSessionClipboardCopy, readOnly],
  );

  const handleClipboardConsent = useCallback(
    (decision: TerminalClipboardDecision | "retry", remember = false) => {
      const prompt =
        clipboardMountedRef.current &&
        clipboardActiveRef.current &&
        (!readOnly || clipboardPrompt?.source === "selection") &&
        clipboardPrompt?.scope === clipboardScope &&
        clipboardPrompt.epoch === clipboardScopeEpoch &&
        clipboardPrompt.generation === clipboardRequestGenerationRef.current
          ? clipboardPrompt
          : null;
      if (prompt === null) return;
      setClipboardPrompt(null);
      if (remember && (decision === "allow" || decision === "block")) {
        if (!writeTerminalClipboardPreference(decision)) {
          toast.error(
            "Couldn't remember your clipboard choice. It applies only to this open terminal.",
            {
              duration: Number.POSITIVE_INFINITY,
              closeButton: true,
            },
          );
        }
      }
      // Saving can synchronously invalidate requests in every mounted terminal.
      const generation = (clipboardRequestGenerationRef.current += 1);
      if (decision !== "retry") {
        clipboardConsentRef.current = {
          scope: clipboardScope,
          decision: decision === "once" ? "ask" : decision,
        };
      }
      if (decision !== "block") {
        queueSessionClipboardCopy({
          scope: clipboardScope,
          epoch: clipboardScopeEpoch,
          generation,
          text: prompt.text,
          source: prompt.source,
          kind: "user",
        });
      }
      sessionRef.current?.focus();
    },
    [clipboardPrompt, clipboardScope, clipboardScopeEpoch, queueSessionClipboardCopy, readOnly],
  );

  const dismissClipboardPrompt = useCallback(() => {
    clipboardRequestGenerationRef.current += 1;
    setClipboardPrompt(null);
    sessionRef.current?.focus();
  }, []);

  const visibleClipboardPrompt =
    clipboardPrompt?.scope === clipboardScope &&
    clipboardPrompt.epoch === clipboardScopeEpoch &&
    clipboardPrompt.generation === clipboardRequestGenerationRef.current &&
    active &&
    (!readOnly || clipboardPrompt.source === "selection")
      ? clipboardPrompt
      : null;

  // Dispose the outgoing session before a remount re-dials. React 18
  // ignores the cleanup function attachSession returns (ref cleanups
  // arrived in React 19), so without this every remount would abandon
  // the previous session — xterm buffers, observers, and all.
  const disposeActiveSession = useCallback(() => {
    dismissFindRef.current();
    sessionRef.current?.dispose();
    sessionRef.current = null;
  }, []);

  useLayoutEffect(() => {
    mountedRef.current = true;
    onStateChangeRef.current?.(stateRef.current);
    return () => {
      mountedRef.current = false;
      // Synchronous so a same-id successor's first report lands after it.
      onStateChangeRef.current?.(null);
      // Deferred so StrictMode's dev-only remount keeps the live attach.
      queueMicrotask(() => {
        if (mountedRef.current) return;
        upgradeCtlRef.current?.abort();
        disposeActiveSession();
      });
    };
  }, [disposeActiveSession]);

  const handleResume = useCallback(async () => {
    if (!onResume) return;
    setResumeError(null);
    try {
      await onResume();
      if (resumeGeneration === undefined) {
        disposeActiveSession();
        setConnectAttempt((attempt) => attempt + 1);
      }
    } catch (error) {
      setResumeError(resumeErrorText(error, resumeTarget));
    }
  }, [onResume, disposeActiveSession, resumeTarget, resumeGeneration]);

  // A new shell whose create may be waking the runner opens its tab at once
  // but attaches only once the create returns.
  const launchMode = useSyncExternalStore(subscribeTerminalLaunches, () =>
    terminalLaunchMode(terminalId),
  );
  const waitingForCreate = launchMode === "wait";

  const attachSession = useCallback(
    (node: HTMLDivElement | null) => {
      if (node === null) return;
      // React re-runs a ref callback for the *same* node whenever the
      // callback's identity changes — here, when the runner's
      // direct-attach advert lands after mount. Retire the previous
      // attach before touching the node: otherwise xterm stacks a
      // second instance inside it (two helper textareas, two
      // renderers) and the superseded upgrade watcher later re-dials
      // on top of the session that replaced it.
      const generation = (attachGenerationRef.current += 1);
      upgradeCtlRef.current?.abort();
      disposeActiveSession();
      node.replaceChildren();
      // Reset to ``connecting`` for every fresh attach so a stale
      // overlay from a previous mount doesn't flash during the
      // handshake. The session's WS ``open`` handler transitions us
      // to ``connected``.
      notifyState({ kind: "connecting" });
      if (waitingForCreate) return;

      // Defer the actual session construction by one microtask so
      // React 19 StrictMode's synchronous attach → cleanup → attach
      // sequence collapses to a single real WS handshake. Without
      // this, the first attach opens a WebSocket, the cleanup closes
      // it 0ms later, and the second attach opens another — the
      // server sees two handshakes per mount in dev. The microtask
      // runs after the entire commit phase: by then the StrictMode
      // cleanup has flipped ``cancelled`` and the first scheduled
      // open is a no-op. The second attach's microtask proceeds and
      // is the one that actually opens the WS.
      let terminalSession: TerminalSession | null = null;
      let cancelled = false;
      const upgradeCtl = new AbortController();
      upgradeCtlRef.current = upgradeCtl;
      // Superseded by a later attach on this node, or unmounted (checked
      // only after the first await)? React 18 never calls the ref cleanup.
      const superseded = () =>
        cancelled || attachGenerationRef.current !== generation || !mountedRef.current;
      void (async () => {
        // The awaited microtask preserves the StrictMode-collapse
        // behavior queueMicrotask provided; the URL resolution (when a
        // direct URL exists) adds real async time, so re-check after
        // every await.
        await Promise.resolve();
        if (superseded()) return;
        // Wait for the session's host before the first dial, so a keyed dial does
        // not reach the wrong replica and cost a 4400 round-trip. A keyless dial
        // sends no key, so there is nothing to wait for.
        if (!keylessRef.current) {
          const hostResolve = resolveSessionHost(sessionId);
          if (hostResolve !== null) await hostResolve;
          if (superseded()) return;
        }
        // Browser WebSockets carry the host ID in the query string so they
        // reach the replica holding the runner tunnel. A host proven keyless
        // dials unkeyed; a hostless session carries the client's own key.
        const routing = ((): { hostId?: string; unkeyed?: boolean } => {
          if (!isHostRoutingEnabled()) return {};
          if (isDatabricksWorkspace() && keylessRef.current) return { unkeyed: true };
          const h = getSessionHost(sessionId);
          if (!h) return {};
          return !isDatabricksWorkspace() || !isHostKeyless(h) ? { hostId: h } : { unkeyed: true };
        })();
        const awaitLaunch = isTerminalLaunching(terminalId);
        dialedDuringLaunchRef.current = awaitLaunch;
        const relayUrl = buildAttachUrl(
          sessionId,
          terminalId,
          readOnly,
          routing.hostId,
          awaitLaunch,
          routing.unkeyed,
        );
        const directUrl = directAttachUrl ? withAttachParams(directAttachUrl, readOnly) : undefined;
        // Never keep the user waiting on the direct path: this resolves
        // direct only when the loopback listener is already known
        // reachable; otherwise it returns the relay URL immediately.
        const url = await resolveInitialAttachUrl(directUrl, relayUrl);
        if (superseded()) return;
        terminalSession = new TerminalSession(
          node,
          url,
          // A session given up for a later attach, or this view unmounting, reports nothing more.
          (next) => {
            if (!superseded()) notifyState(next);
          },
          isDarkRef.current,
          notifyActivity,
          // Typing makes an earlier "is this shell idle?" reading of this shell out of date.
          () => {
            noteTerminalInput(sessionId, terminalId);
            notifyInput();
          },
          !readOnly && activeRef.current,
          notifyClipboardRequest,
          focusOnConnectRef.current,
          terminalId === "terminal_codex_main",
          notifyFileLink,
          terminalColorsRef.current,
          filePathLinks,
        );
        sessionRef.current = terminalSession;
        terminalSession.setInputTransform(extraKeysTransformRef.current);
        // Relay-connected with a direct URL on offer: negotiate the
        // loopback upgrade in the background. In Chrome this is what
        // raises the Local Network Access prompt; the probe socket
        // waits out the user's decision behind the live relay session.
        // On success, re-dial — the known-good cache makes the remount
        // pick the direct URL.
        if (directUrl !== undefined && url === relayUrl) {
          const upgraded = await watchDirectUpgrade(directUrl, upgradeCtl.signal);
          if (superseded() || !upgraded) return;
          disposeActiveSession();
          setConnectAttempt((attempt) => attempt + 1);
        }
      })();
      return () => {
        cancelled = true;
        upgradeCtl.abort();
        terminalSession?.dispose();
        sessionRef.current = null;
        onStateChangeRef.current?.(null);
      };
    },
    [
      sessionId,
      terminalId,
      readOnly,
      directAttachUrl,
      notifyState,
      notifyActivity,
      notifyInput,
      notifyClipboardRequest,
      notifyFileLink,
      filePathLinks,
      disposeActiveSession,
      waitingForCreate,
    ],
  );

  // Push theme changes into the live session without remounting.
  useEffect(() => {
    sessionRef.current?.setTheme(isDark, terminalColors);
  }, [isDark, terminalColors]);

  useEffect(() => {
    sessionRef.current?.setClipboardEnabled(!readOnly && active);
  }, [readOnly, active]);

  const stateRef = useRef(state);
  stateRef.current = state;

  const touchClient = useTouchClient();
  const sendTouchKey = useCallback((key: TerminalTouchKey) => {
    sessionRef.current?.sendTouchKey(key);
  }, []);
  const armTouchCtrl = useCallback((onUsed: (() => void) | null) => {
    const session = sessionRef.current;
    session?.armCtrl(onUsed);
    // The chord's letter comes from the on-screen keyboard, so bring it up.
    if (onUsed !== null) session?.focus();
  }, []);
  const readOnlyRef = useRef(readOnly);
  readOnlyRef.current = readOnly;

  // The pane around the engine: where file pastes and drops are taken and the drop cue shows.
  const serverInfo = useServerInfo();
  const fileInputEnabled = isFeatureEnabled(serverInfo, "terminal_file_upload");
  const [filePane, setFilePane] = useState<HTMLDivElement | null>(null);
  // Null while the desktop shell is asked, so a drop then never sends a copy of a local file.
  const [localPathsAvailable, setLocalPathsAvailable] = useState<boolean | null>(() =>
    hasTerminalLocalPathsBridge() ? null : false,
  );
  useEffect(() => {
    if (!fileInputEnabled) return;
    let current = true;
    void terminalLocalPathsAvailable().then((found) => {
      if (current) setLocalPathsAvailable(found);
    });
    return () => {
      current = false;
    };
  }, [fileInputEnabled]);
  const desktopHostId = useDesktopHostId();
  const desktopHostIdRef = useRef(desktopHostId);
  desktopHostIdRef.current = desktopHostId;
  const desktopHostIdRead = useDesktopHostIdRead();
  const desktopHostIdReadRef = useRef(desktopHostIdRead);
  desktopHostIdReadRef.current = desktopHostIdRead;
  // A gesture binds to this session object, attach and host; anything else changing ends it.
  const fileDropTarget = useCallback((): TerminalDropTarget | null => {
    const session = sessionRef.current;
    const sessionHostId = getSessionHost(sessionId) ?? null;
    if (!session) return null;
    // takesDrops, not focus: a drop on an unfocused pane or unselected grid cell is meant for it.
    if (!takesDropsRef.current || stateRef.current.kind !== "connected" || readOnlyRef.current) {
      return null;
    }
    const generation = attachGenerationRef.current;
    return {
      sessionHostId,
      hostIsThisMachine: hostIsThisMachine(
        sessionHostId,
        desktopHostIdReadRef.current ? desktopHostIdRef.current : undefined,
      ),
      // Only this session's terminal: the server and its runner check that again.
      send: (file, guard) => sendTerminalFile(sessionId, terminalId, file, guard),
      isCurrent: () =>
        takesDropsRef.current &&
        sessionRef.current === session &&
        attachGenerationRef.current === generation &&
        stateRef.current.kind === "connected" &&
        !readOnlyRef.current &&
        (getSessionHost(sessionId) ?? null) === sessionHostId,
      type: (text, onResult) => {
        session.pasteCommand(text, onResult);
        // Dropping on a terminal moves the keyboard into it, as a native terminal does.
        session.focus();
      },
    };
  }, [sessionId, terminalId]);
  const isFileDragActive = useTerminalFileInput({
    pane: filePane,
    enabled: fileInputEnabled,
    readOnly,
    noticeId: `terminal-files:${sessionId}:${terminalId}`,
    localPathsAvailable,
    dropTarget: fileDropTarget,
  });
  const sessionIsHere = hostIsThisMachine(
    getSessionHost(sessionId) ?? null,
    desktopHostIdRead ? desktopHostId : undefined,
  );
  const dropLabel = terminalDropLabel(
    // Until the shell says whether it types paths, and if so which host is here, a drop is refused.
    readOnly || localPathsAvailable === null || (localPathsAvailable && sessionIsHere === null),
    localPathsAvailable === true && sessionIsHere === true,
  );

  // An early attach can be refused before its shell exists (4404 before
  // registration, 4500 while the runner is being rebound). After the create
  // succeeds, retry once without ``await_launch``. Deliberate closes (e.g.
  // 4405 detached) and closes after the shell produced output are left alone.
  const closedByOwnLaunch = state.kind === "closed" && LAUNCH_REFUSAL_CODES.has(state.code);
  useEffect(() => {
    if (!dialedDuringLaunchRef.current || launchMode !== null || !closedByOwnLaunch) return;
    dialedDuringLaunchRef.current = false;
    reconnectAttemptsRef.current = 0;
    disposeActiveSession();
    setConnectAttempt((attempt) => attempt + 1);
  }, [launchMode, closedByOwnLaunch, disposeActiveSession]);
  const refusedDuringLaunch = launchMode === "attach" && closedByOwnLaunch;
  const previousResumeGeneration = useRef(resumeGeneration);
  useEffect(() => {
    if (previousResumeGeneration.current === resumeGeneration) return;
    previousResumeGeneration.current = resumeGeneration;
    if (resumeGeneration === undefined) return;
    setResumeError(null);
    const current = stateRef.current;
    if (current.kind === "connected") return;
    reconnectAttemptsRef.current = 0;
    disposeActiveSession();
    setConnectAttempt((attempt) => attempt + 1);
  }, [resumeGeneration, disposeActiveSession]);

  // On the hidden→visible edge of a pre-warmed surface: focus the
  // terminal (the session's WS-open focus is a no-op while the element is
  // hidden — visibility:hidden elements aren't focusable), and if the
  // transport dropped while the surface sat in the background — possibly
  // exhausting the reconnect budget with nobody watching — retry
  // immediately with a fresh budget. Reveal is a user signal, exactly
  // like the visibilitychange redial for frozen tabs. Deliberate closes
  // (4xxx) keep the dead-end overlay as ever.
  const wasActiveRef = useRef(active);
  useEffect(() => {
    if (active && !wasActiveRef.current) {
      sessionRef.current?.focus();
      const current = stateRef.current;
      if (current.kind === "closed" && isReconnectableTerminalClose(current.code)) {
        reconnectAttemptsRef.current = 0;
        disposeActiveSession();
        setConnectAttempt((attempt) => attempt + 1);
      }
    }
    wasActiveRef.current = active;
  }, [active, disposeActiveSession]);

  // Push code-font changes (Settings → Appearance) into the live session the
  // same way — xterm is a fixed-pixel widget, so it can't follow a CSS variable
  // like the chrome font and must be told imperatively. The subscription
  // outlives individual re-dials (sessionRef is swapped in place), and a fresh
  // session reads the current pref at construction, so a change made while
  // disconnected still lands on reconnect.
  useEffect(() => {
    return subscribeCodeFont((font) => {
      sessionRef.current?.setFont(font);
    });
  }, []);

  // Auto-reconnect on transport-level drops (background-tab freezes,
  // server restarts — see isUnexpectedTerminalClose). Deliberate
  // closes keep the dead-end overlay so a terminal the server ended
  // isn't resurrected in a loop. The re-dial reuses the resume path's
  // remount: bumping connectAttempt swaps the keyed mount node, which
  // disposes the dead session and attaches a fresh one — tmux
  // re-renders the full screen on attach, so nothing visible is lost.
  useEffect(() => {
    if (state.kind === "connected") {
      connectedAtRef.current = Date.now();
      setReconnectPending(false);
      return;
    }
    // "connecting" (a re-dial in flight) keeps the pending flag;
    // "error" is transient and always followed by a close event.
    if (state.kind !== "closed") return;
    // Wrong-replica close (4400): the keyed request reached the wrong replica.
    // Mark the host keyless so the next dial skips the key, and re-dial
    // immediately without backoff (the correct route is one handshake away).
    // One-shot: if we're ALREADY keyless and still get 4400, the host is
    // genuinely unreachable from here — stop, don't loop.
    if (state.code === WS_CLOSE_WRONG_REPLICA && isDatabricksWorkspace()) {
      if (keylessRef.current) {
        setReconnectPending(false);
        return;
      }
      keylessRef.current = true;
      const hostId = getSessionHost(sessionId);
      if (hostId) markHostKeyless(hostId);
      setReconnectPending(true);
      disposeActiveSession();
      setConnectAttempt((attempt) => attempt + 1);
      return;
    }
    if (!isReconnectableTerminalClose(state.code)) {
      setReconnectPending(false);
      return;
    }
    // A connection that survived RECONNECT_STABLE_MS before dropping
    // is a fresh outage — restore the full retry budget before
    // charging this attempt.
    if (
      connectedAtRef.current !== null &&
      Date.now() - connectedAtRef.current >= RECONNECT_STABLE_MS
    ) {
      reconnectAttemptsRef.current = 0;
    }
    connectedAtRef.current = null;
    if (reconnectAttemptsRef.current >= RECONNECT_BACKOFF_MS.length) {
      setReconnectPending(false);
      return;
    }
    const delay = RECONNECT_BACKOFF_MS[reconnectAttemptsRef.current];
    reconnectAttemptsRef.current += 1;
    setReconnectPending(true);
    // Re-dial on whichever fires first: the backoff timer (visible
    // tabs), or the tab becoming visible again — frozen background
    // tabs don't run timers, but they do deliver visibilitychange on
    // thaw, which is exactly the moment the user is back and looking.
    let redialed = false;
    const redial = () => {
      if (redialed) return;
      redialed = true;
      disposeActiveSession();
      setConnectAttempt((attempt) => attempt + 1);
    };
    const timer = window.setTimeout(redial, delay);
    const onVisible = () => {
      if (document.visibilityState === "visible") redial();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [state, disposeActiveSession, sessionId]);

  // `isolate` scopes the status overlay's z-index to this surface so it
  // can't paint over body-portaled UI such as the header's session menu.
  return (
    <div
      ref={rootRef}
      data-testid="terminal-view"
      data-state={state.kind}
      data-terminal-id={terminalId}
      data-terminal-theme={isDark ? "dark" : "light"}
      className="relative isolate flex min-h-0 flex-1 flex-col"
    >
      {visibleClipboardPrompt !== null && (
        <TerminalClipboardPrompt
          reason={visibleClipboardPrompt.reason}
          canRemember={canRememberTerminalClipboardPreference()}
          copyFailed={visibleClipboardPrompt.copyFailed === true}
          onDecision={handleClipboardConsent}
          onRetry={() => handleClipboardConsent("retry")}
          onDismiss={dismissClipboardPrompt}
        />
      )}
      <div
        ref={setFilePane}
        className="relative min-h-0 flex-1 overflow-hidden p-3"
        style={{ backgroundColor: terminalBackground }}
      >
        <div key={connectAttempt} ref={attachSession} className="h-full w-full overflow-hidden" />
        {find.open && (
          <FindBar
            label="Find in terminal"
            query={find.query}
            onQueryChange={find.setQuery}
            options={find.options}
            onOptionsChange={find.setOptions}
            status={find.status}
            hasMatches={find.hasMatches}
            onNext={find.next}
            onPrevious={find.previous}
            onClose={find.close}
            focusRequest={find.focusRequest}
            testIdPrefix="terminal-find"
            className="absolute top-2 right-2 z-20 max-w-[calc(100%-1rem)]"
          />
        )}
        {state.kind !== "connected" && (
          <StatusOverlay
            state={refusedDuringLaunch ? { kind: "connecting" } : state}
            startingShell={waitingForCreate || refusedDuringLaunch}
            reconnectPending={reconnectPending}
            onResume={onResume ? handleResume : undefined}
            resumeTarget={resumeTarget}
            resumePending={resumePending}
            resumeError={resumeError}
          />
        )}
        {isFileDragActive && filePane !== null && (
          <FileDropOverlay container={filePane} label={dropLabel} />
        )}
      </div>
      {touchClient && !readOnly && (
        <TerminalKeyBar
          // A new attach starts with Ctrl disarmed, so the bar does too.
          key={`${connectAttempt}:${state.kind}`}
          backgroundColor={terminalBackground}
          enabled={state.kind === "connected"}
          onKey={sendTouchKey}
          onArmCtrl={armTouchCtrl}
        />
      )}
      {/* Not rendered at all (rather than hidden) off touch devices, so the
          desktop terminal DOM and refit behaviour are unchanged. */}
      {showExtraKeys && <TerminalExtraKeys target={extraKeysTarget} />}
    </div>
  );
}

function StatusOverlay({
  state,
  startingShell,
  reconnectPending,
  onResume,
  resumeTarget,
  resumePending,
  resumeError,
}: {
  state: ConnectionState;
  /** True while a new shell waits for its create before attaching. */
  startingShell: boolean;
  /** True while an automatic re-dial is scheduled for a closed bridge. */
  reconnectPending: boolean;
  onResume?: () => void | Promise<void>;
  resumeTarget: "session" | "sandbox";
  resumePending: boolean;
  resumeError: string | null;
}) {
  // Render outside the xterm container so close/error messages don't
  // pollute the scrollback buffer the way ANSI-escape writes would.
  return (
    <div className="absolute inset-0 z-[10000] flex items-center justify-center bg-background/85 text-ui text-foreground backdrop-blur-[1px]">
      {state.kind === "connecting" && (
        <span className="flex items-center gap-2">
          <Loader2Icon className="size-4 animate-spin" />
          {startingShell ? "Starting shell…" : "Connecting…"}
        </span>
      )}
      {state.kind === "closed" && reconnectPending && (
        // An automatic re-dial is scheduled — show recovery, not the
        // dead-end message, so a transient drop never reads as fatal.
        <span data-testid="terminal-reconnecting" className="flex items-center gap-2">
          <Loader2Icon className="size-4 animate-spin" />
          Reconnecting…
        </span>
      )}
      {state.kind === "closed" && !reconnectPending && (
        <div className="flex flex-wrap items-center justify-center gap-2 px-3">
          <span>Bridge closed: {state.reason}</span>
          {onResume && (
            <Button
              type="button"
              size="xs"
              variant="secondary"
              onClick={onResume}
              disabled={resumePending}
              className="border-zinc-500/50 bg-zinc-100 text-zinc-950 hover:bg-white"
              componentId="diagnostics.terminal.resume"
            >
              {resumePending ? "Resuming…" : `Resume ${resumeTarget}`}
            </Button>
          )}
          {resumeError && (
            <span className="basis-full text-center text-sm text-destructive">{resumeError}</span>
          )}
        </div>
      )}
      {state.kind === "error" && <span>Bridge error</span>}
    </div>
  );
}

function resumeErrorText(error: unknown, target: string): string {
  if (error instanceof Error && error.message) return `Couldn't resume ${target}: ${error.message}`;
  return `Couldn't resume ${target}.`;
}

/**
 * Build the path + query for the resource-addressed attach endpoint.
 *
 * The terminal is addressed by its opaque resource id (the server's
 * canonical key), so user-derived names never appear in the path —
 * dodges URL-encoding pitfalls for names with slashes or reserved
 * characters.
 *
 * Pure helper — exported for direct unit testing. Production code
 * should call :func:`buildAttachUrl`.
 *
 * :param sessionId: Session/conversation identifier,
 *     e.g. ``"conv_abc123"``.
 * :param terminalId: Opaque terminal resource id,
 *     e.g. ``"terminal_bash_s1"``.
 * :param readOnly: If true, requests a read-only attach. Forwarded
 *     to the server as ``?read_only=true``.
 * :param hostId: The session's host_id, forwarded as ``?omnigent_slice_key=``.
 * :param awaitLaunch: If true, the terminal's create request is still in
 *     flight; ``?await_launch=true`` asks the server to wait for it.
 * :returns: The path-and-query portion of the WS URL, e.g.
 *     ``"/v1/sessions/.../resources/terminals/.../attach"``.
 */
export function buildAttachPath(
  sessionId: string,
  terminalId: string,
  readOnly: boolean,
  hostId?: string,
  awaitLaunch = false,
): string {
  const path =
    `/v1/sessions/${encodeURIComponent(sessionId)}` +
    `/resources/terminals/${encodeURIComponent(terminalId)}/attach`;
  // Query params are only emitted when set, so the common (unsharded) case
  // keeps URLs short and stable for anything that greps the access log.
  // ``omnigent_slice_key`` pins this WebSocket to the replica holding the
  // tunnel: a browser WS handshake can't carry request headers, so the routing
  // key rides the query string — the one part of the handshake page JS controls
  // — and the server ignores it as an app param.
  const params = new URLSearchParams();
  if (readOnly) params.set("read_only", "true");
  if (hostId) params.set("omnigent_slice_key", hostId);
  if (awaitLaunch) params.set("await_launch", "true");
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

/**
 * Build the WebSocket URL for the resource-addressed attach endpoint.
 *
 * Uses the current page's origin so the URL works whether the SPA is
 * served from the Omnigent server itself or via the Vite dev proxy.
 * ``ws:``/``wss:`` matches the page's ``http:``/``https:``.
 *
 * :param sessionId: Session/conversation identifier.
 * :param terminalId: Opaque terminal resource id.
 * :param readOnly: If true, requests a read-only attach.
 * :param hostId: The session's host_id, forwarded as the routing key
 *     ``?omnigent_slice_key=``.
 * :param awaitLaunch: Wait for a terminal whose create is still in flight.
 * :param unkeyed: Dial without a routing key (a host whose tunnels connected without one).
 * :returns: The fully-qualified ``ws(s)://`` URL.
 */
function buildAttachUrl(
  sessionId: string,
  terminalId: string,
  readOnly: boolean,
  hostId?: string,
  awaitLaunch = false,
  unkeyed = false,
): string {
  // Delegates origin/prefix resolution to the embed host when present
  // (standalone falls back to the current page's origin).
  return resolveWebSocketUrl(
    buildAttachPath(sessionId, terminalId, readOnly, hostId, awaitLaunch),
    {
      unkeyed,
    },
  );
}
