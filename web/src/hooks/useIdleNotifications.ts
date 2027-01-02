import { useLoadedConversations } from "@/hooks/useSidebarData";
// Surfaces "a session needs your attention" as OS notifications and a
// dock/taskbar badge. Rides the existing conversations poll (no new backend
// signal).
//
// Notifications fire on two "attention" TRANSITIONS, diffed against the
// previous snapshot:
//   * a turn finishing — status `running` -> `idle`/`failed`
//   * a new elicitation — `pending_elicitations_count` increased (the agent
//     is asking the user for input)
//
// A turn-end is DEFERRED by a short settle window. Agents that work in steps
// emit a `running` -> `idle` edge per step and then resume, so each step would
// otherwise look like "finished." We wait `IDLE_SETTLE_MS` and only notify if
// the session is STILL idle then — a next step (status back to `running`)
// cancels the pending cue, so a multi-step task notifies once at the end
// instead of once per step. A new elicitation ("needs response") is exempt and
// surfaced immediately: it's a stable waiting-on-you state, not a step edge.
//
// The dock badge is NOT transition-based: it's recomputed from the full
// conversation list every tick using the same persistent definition as the
// sidebar — sessions with unseen activity (`isConversationUnseen`, backed by
// the localStorage last-seen baseline) plus sessions awaiting input (pending
// elicitations). That keeps it correct across reloads and counts sessions
// that finished while the app was closed. By default a session is suppressed
// only while the user is actively viewing it: the window is focused AND it's
// the open conversation. The macOS desktop's Always mode bypasses that
// notification suppression so the active conversation alerts too.
//
// Notification delivery is on by default. The desktop mode controls focused
// active-conversation suppression rather than globally disabling delivery. In
// a plain browser the Web Notifications API still requires a permission grant, so we
// request it once, lazily, off the first genuine user gesture (prompting on
// load gets downgraded to Chrome's "quiet UI" and silently never appears).
// Granting permission is the opt-in; denying it is respected and never
// re-prompted. Under the Electron desktop shell the OS notification path
// manages permission, so that gate doesn't apply.

import { useEffect, useRef, useState } from "react";
import { useNavigate } from "@/lib/routing";
import type { Conversation } from "@/hooks/useConversations";
import {
  getNotificationPermission,
  requestNotificationPermission,
  showNotification,
} from "@/lib/browserNotifications";
import {
  type BadgeActivation,
  getNativeNotificationMode,
  isNativeShell,
  onNativeNotificationActivated,
  onNativeNotificationModeChanged,
  onOpenPath,
  setBadgeCount,
} from "@/lib/nativeBridge";
import { fetchLastAssistantText } from "@/lib/lastAssistantText";
import {
  buildElicitationMap,
  buildStatusMap,
  computeUnreadBadgeIds,
  type ConversationStatus,
  detectIdleTransitions,
  detectNewElicitations,
} from "@/lib/idleTransitions";
import { hasSeenSince, isConversationUnseen, useUnseenTick } from "@/hooks/useUnseenConversations";
import { prepareLaunchRoute } from "@/shell/floatingComposer/floatingLaunch";
import { conversationDisplayLabel } from "@/shell/sidebarNav";
import {
  isConversationMuted,
  isInMutedProject,
  isSessionMuted,
  useMutedProjects,
} from "@/lib/sessionMute";
import {
  isHeldForBackgroundWork,
  useHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";

const IDLE_BODY = "Agent finished and is ready for your input.";
const ELICITATION_BODY = "Agent is asking for your input.";

// How long a session must stay idle after a turn ends before it's treated as
// "actually done" and notified — long enough that an imminent next step (the
// agent resuming to `running`) cancels the cue, so step-by-step agents don't
// fire a notification per step.
const IDLE_SETTLE_MS = 10_000;

// The server fails a launch input its agent hasn't confirmed after ten minutes without
// changing the session's status, so a launch's hold lapses then.
const LAUNCH_HOLD_MS = 10 * 60_000;

/** Whether a managed launch is still handing over its queued first input. */
function isHandingOverLaunch(row: Conversation): boolean {
  const startup = row.labels?.["omnigent.startup"];
  return startup === "pending" || startup === "ready";
}

/**
 * Attach a one-shot listener that requests notification permission on the
 * first user gesture, then removes itself. Only prompts when the grant is
 * still `default` (never re-asks after grant or denial).
 */
function useLazyPermissionRequest(): void {
  useEffect(() => {
    if (getNotificationPermission() !== "default") return;
    const handler = () => {
      void requestNotificationPermission();
    };
    // `once` auto-removes the listener after it fires the first time.
    window.addEventListener("pointerdown", handler, { once: true });
    window.addEventListener("keydown", handler, { once: true });
    return () => {
      window.removeEventListener("pointerdown", handler);
      window.removeEventListener("keydown", handler);
    };
  }, []);
}

/** True when the app window currently has focus (SSR-safe default true). */
function isWindowFocused(): boolean {
  if (typeof document === "undefined") return true;
  return typeof document.hasFocus === "function" ? document.hasFocus() : true;
}

/**
 * Watch the conversations list for sessions that need attention and surface
 * them as OS notifications plus a dock/taskbar badge. Mount once, app-wide.
 *
 * Surfaces a turn finishing (`running` → `idle`/`failed`) and a new
 * elicitation. The previous-snapshot refs seed from the first observed
 * value, so sessions already idle at load never fire — only a fresh
 * transition observed by this client does.
 *
 * The badge reflects the number of unread sessions — the same definition the
 * sidebar uses: sessions with unseen activity since the user last had them
 * open (`isConversationUnseen`) plus sessions awaiting input (pending
 * elicitations). It's recomputed from the conversation list every tick (no
 * accumulated state), so it survives reloads and counts sessions that
 * finished while the app was closed. The actively-viewed session is cleared
 * the moment the user views it.
 *
 * :param activeConversationId: The conversation currently open in the UI, or
 *   undefined on a non-chat route, e.g. ``"conv_abc123"``. Used to suppress
 *   the badge and, unless desktop Always mode is active, the notification for
 *   the session the user is actively viewing.
 */
export function useIdleNotifications(activeConversationId?: string): void {
  const navigate = useNavigate();
  // `data` subtracts answers in flight; new prompts are detected on the server's counts.
  const { data, serverRows } = useLoadedConversations();
  const prevStatus = useRef<Map<string, ConversationStatus>>(new Map());
  const prevElicitations = useRef<Map<string, number>>(new Map());
  // Last badge state sent to the shell, as a `count|navigatePath|title|body` key.
  // `null` (nothing sent yet) makes the FIRST computation send unconditionally —
  // including 0 — so a badge left over in the Electron main process from before
  // a reload (it keeps a per-window count that survives in-window navigations)
  // is corrected instead of sticking stale. Keying on the full activation
  // (target + title + body), not just the count, re-sends when the single unread
  // session changes — or is renamed — even if the count holds, so the Android
  // badge notification's tap target and text stay current.
  const lastSentBadge = useRef<string | null>(null);
  // Latest conversation list, so the focus listener (mounted once) can
  // recompute the badge without re-subscribing on data changes. `null` until
  // the first fetch resolves — the badge is never computed from a
  // still-loading list, so a reload doesn't flash the stale count to 0
  // before correcting it.
  const latestConversations = useRef<Conversation[] | null>(null);
  // Deferred turn-end notifications, keyed by conversation id. A `running` →
  // `idle` edge schedules one; the session resuming (`running` again) clears it
  // before it fires, so only a settled idle — the real end — notifies.
  const idleNotifyTimers = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  // Sessions we've already beeped a turn-end for and the user hasn't viewed
  // since. A session that finishes again while its notification is still
  // outstanding must NOT beep again — "sound only when a new banner appears,
  // not when re-ringing one that's already there." This also collapses the
  // multiple turn-ends a single async task produces (e.g. launching subagents,
  // then reporting back) into one beep. Cleared when the user views the session
  // or it drops off the list, so a later finish can notify again.
  const notifiedSessions = useRef<Set<string>>(new Set());
  // Each session's own last observed mute, kept after a row leaves the list so a
  // preview still loading for a muted session stays silent. Project mutes are read live.
  const mutedSessions = useRef<Set<string>>(new Set());
  // Turn-ends held while the session's background work runs or its launch hands over its
  // input, each with its time and whether it was already read when held; scheduled like
  // a fresh turn-end once the hold ends.
  const heldTurnEnds = useRef<Map<string, { updatedAt: number; seenWhenHeld: boolean }>>(new Map());
  // Launches listed idle during their hand-over, and those whose hand-over has since ended,
  // so a startup label a failed input leaves behind can't hold later turn-ends. Reset once it clears.
  const launchListedIdle = useRef<Set<string>>(new Set());
  const launchHoldsSpent = useRef<Set<string>>(new Set());
  const launchHoldLapses = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  // A launch going idle before its queued input starts isn't a finished turn.
  const isHeldForLaunch = (row: Conversation) =>
    isHandingOverLaunch(row) && !launchHoldsSpent.current.has(row.id);
  const isTurnEndHeld = (row: Conversation) => isHeldForBackgroundWork(row) || isHeldForLaunch(row);
  const holdTurnEnd = (row: Conversation) => {
    heldTurnEnds.current.set(row.id, {
      updatedAt: row.updated_at,
      seenWhenHeld: hasSeenSince(row.id, row.updated_at),
    });
    const id = row.id;
    if (!isHeldForLaunch(row) || launchHoldLapses.current.has(id)) return;
    launchHoldLapses.current.set(
      id,
      setTimeout(() => {
        launchHoldLapses.current.delete(id);
        launchHoldsSpent.current.add(id);
        settleHeldTurnEnds();
      }, LAUNCH_HOLD_MS),
    );
  };

  useLazyPermissionRequest();

  // Keep `activeConversationId` readable from the focus listener (mounted once)
  // without re-subscribing on every navigation.
  const activeIdRef = useRef<string | undefined>(activeConversationId);
  activeIdRef.current = activeConversationId;

  // Keep the latest `navigate` readable from the once-mounted native-click
  // listener below without re-subscribing whenever the router identity changes.
  const navigateRef = useRef(navigate);
  navigateRef.current = navigate;

  // Window focus, tracked from the authoritative DOM focus/blur events (and any
  // pointer/key interaction, which implies our window has focus) instead of a
  // polled `document.hasFocus()`. In the Electron shell `document.hasFocus()`
  // can report the focused window as unfocused, which defeated the "focused +
  // open conversation → suppress" rule and let the session you were actively
  // viewing fire a notification (silent before this feature; audible once a
  // sound was added). Seeded from `isWindowFocused()`; corrected by the
  // listeners in the effect below.
  const windowFocusedRef = useRef<boolean>(isWindowFocused());
  const notificationModeRef = useRef<"when-away" | "always">("when-away");
  const notificationSnapshotsSeeded = useRef(false);
  // Browsers have no native preference to load. In the desktop shell, hold
  // transition processing until the persisted mode is known so a focused
  // completion cannot be consumed under the temporary `when-away` default.
  const [notificationModeReady, setNotificationModeReady] = useState(() => !isNativeShell());

  useEffect(() => {
    let mounted = true;
    let receivedModeChange = false;
    const unsubscribe = onNativeNotificationModeChanged((mode) => {
      receivedModeChange = true;
      notificationModeRef.current = mode;
      setNotificationModeReady(true);
    });
    void getNativeNotificationMode().then((mode) => {
      // A Settings save event is newer than the startup read, even if its callback wins
      // the race by only a few milliseconds.
      if (!mounted || receivedModeChange) return;
      notificationModeRef.current = mode;
      setNotificationModeReady(true);
    });
    return () => {
      mounted = false;
      unsubscribe();
    };
  }, []);

  // Desktop shell only: clicking an OS notification can't run the web
  // `onClick` closure (it never crosses the IPC boundary), so the shell sends
  // back the notification's in-app path and we route to it here — making a
  // native toast click open its conversation, matching the browser path.
  useEffect(() => {
    return onNativeNotificationActivated((path) => navigateRef.current(path));
    // navigateRef is stable; the listener is mounted once for the app's life.
  }, []);

  // Desktop shell only: native menu actions and same-server deep links send a basename-less
  // in-app path; route it like notification clicks, showing a floating launch's note first.
  useEffect(() => {
    return onOpenPath((path) => {
      prepareLaunchRoute(path);
      navigateRef.current(path);
    });
  }, []);

  // Clear any deferred turn-end timers on unmount so a pending cue can't fire
  // into a torn-down tree.
  useEffect(() => {
    const timers = idleNotifyTimers.current;
    const lapses = launchHoldLapses.current;
    return () => {
      for (const timer of [...timers.values(), ...lapses.values()]) clearTimeout(timer);
      timers.clear();
      lapses.clear();
    };
  }, []);

  // Send the badge count (with an Android tap target + descriptive text) when
  // it differs from the last one sent. No-op in a plain browser (`setBadgeCount`
  // is inert outside a native shell).
  const pushBadge = (ids: Set<string>, conversations: Conversation[]) => {
    const count = ids.size;
    const activation = badgeActivationFor(ids, conversations);
    const key = `${count}|${activation?.navigatePath ?? ""}|${activation?.title ?? ""}|${activation?.body ?? ""}`;
    if (key === lastSentBadge.current) return;
    lastSentBadge.current = key;
    // Omit the second arg when there's nothing unread, so shells expecting the
    // bare-count call (and its tests) keep matching.
    if (activation) void setBadgeCount(count, activation);
    else void setBadgeCount(count);
  };

  // Defer: a turn-end notifies only if the session is STILL idle after the
  // settle window (a step-by-step agent resumes before then, which the list
  // effect's resume loop cancels). Re-arm if one was already pending.
  const scheduleTurnEnd = (conversation: Conversation) => {
    const id = conversation.id;
    const timers = idleNotifyTimers.current;
    const existing = timers.get(id);
    if (existing !== undefined) clearTimeout(existing);
    timers.set(
      id,
      setTimeout(() => {
        timers.delete(id);
        const latestRow = () =>
          latestConversations.current?.find((row) => row.id === id) ?? conversation;
        // Re-check suppression at fire time — the user may have opened the
        // session (or refocused the window), or muted it, during the settle window.
        // A project mute changes no row, so it's read live for the session's latest row.
        if (
          notificationModeRef.current !== "always" &&
          windowFocusedRef.current &&
          id === activeIdRef.current
        )
          return;
        const mutedNow = () => mutedSessions.current.has(id) || isInMutedProject(latestRow());
        if (mutedNow()) return;
        // Background work started during the settle window or the preview fetch:
        // wait for it too.
        const heldNow = () => {
          if (!isTurnEndHeld(latestRow())) return false;
          holdTurnEnd(latestRow());
          return true;
        };
        if (heldNow()) return;
        // Mark it beeped so a later finish stays silent until the user has
        // viewed this session.
        notifiedSessions.current.add(id);
        // Agent's final words as the body when fetchable, else IDLE_BODY.
        // Muting while the preview loads still silences it.
        notifyWithPreview(
          conversation,
          navigateRef.current,
          () => mutedNow() || heldNow(),
          notifiedSessions.current,
        );
      }, IDLE_SETTLE_MS),
    );
  };

  // Drop held turn-ends whose session resumed, left the list, was read, or is muted
  // or offline (an offline runner's background flag reads false); deliver the
  // rest once their hold ends.
  const settleHeldTurnEnds = () => {
    const conversations = latestConversations.current;
    if (conversations === null) return;
    const rows = new Map(conversations.map((conversation) => [conversation.id, conversation]));
    const viewedId = windowFocusedRef.current ? activeIdRef.current : undefined;
    for (const [id, held] of heldTurnEnds.current) {
      const row = rows.get(id);
      const alwaysViewing = notificationModeRef.current === "always" && id === viewedId;
      if (
        row === undefined ||
        (!alwaysViewing && !held.seenWhenHeld && hasSeenSince(id, held.updatedAt)) ||
        row.archived ||
        row.status === "running" ||
        row.runner_online === false ||
        isConversationMuted(row) ||
        notifiedSessions.current.has(id) ||
        (id === viewedId && !alwaysViewing)
      ) {
        heldTurnEnds.current.delete(id);
      } else if (!isTurnEndHeld(row)) {
        heldTurnEnds.current.delete(id);
        scheduleTurnEnd(row);
      }
    }
  };

  // Refocusing the window (focused on the open conversation) marks that
  // conversation read: recompute from the latest list with windowFocused
  // true, which drops the actively-viewed id from the count. The persistent
  // last-seen baseline is advanced by ChatPage's `useMarkConversationSeen`,
  // so the next data tick agrees with this immediate recompute.
  useEffect(() => {
    const onFocus = () => {
      windowFocusedRef.current = true;
      settleHeldTurnEnds();
      const convs = latestConversations.current;
      if (convs === null) return;
      const next = computeUnreadBadgeIds(convs, activeIdRef.current, true, isConversationUnseen);
      pushBadge(next, convs);
    };
    const onBlur = () => {
      windowFocusedRef.current = false;
    };
    // Interacting with the page means our window is focused — a backstop for
    // when it loaded already-focused (no `focus` event fires to seed the ref)
    // or when `document.hasFocus()` seeded it wrong.
    const onInteract = () => {
      windowFocusedRef.current = true;
    };
    window.addEventListener("focus", onFocus);
    window.addEventListener("blur", onBlur);
    window.addEventListener("pointerdown", onInteract);
    window.addEventListener("keydown", onInteract);
    return () => {
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("blur", onBlur);
      window.removeEventListener("pointerdown", onInteract);
      window.removeEventListener("keydown", onInteract);
    };
    // pushBadge only touches refs, so the once-mounted listener stays fresh.
  }, []);

  // Marking a row read/unread in the sidebar rewrites the last-seen map;
  // recompute the dock badge from the current list so it agrees with the
  // dot immediately, without waiting for the next conversations poll.
  const unseenTick = useUnseenTick();
  // Muting a project changes no row, so the badge recomputes on it directly.
  const mutedProjects = useMutedProjects();
  // Turning the hold off, or muting a project, changes no row either.
  const holdForBackgroundWork = useHoldNotificationsForBackgroundWork();
  useEffect(() => {
    settleHeldTurnEnds();
    const convs = latestConversations.current;
    if (convs === null) return;
    const next = computeUnreadBadgeIds(
      convs,
      activeIdRef.current,
      windowFocusedRef.current,
      isConversationUnseen,
    );
    pushBadge(next, convs);
    // These helpers and the focus state are refs; rerun when the map, mutes or hold change.
  }, [unseenTick, mutedProjects, holdForBackgroundWork]);

  useEffect(() => {
    // Still loading — don't compute a badge from an absent list (and don't
    // bump lastSentBadge), so the first real computation below sends
    // unconditionally.
    if (data === undefined) return;
    const conversations = data.pages.flatMap((page) => page.data);
    latestConversations.current = conversations;
    for (const conversation of conversations) {
      if (isSessionMuted(conversation)) mutedSessions.current.add(conversation.id);
      else mutedSessions.current.delete(conversation.id);
    }
    // A hand-over ends when the launch fails or runs after being listed idle, whether or
    // not its turn-end was held, so a lingering label can't hold a later turn-end.
    for (const conversation of conversations) {
      const { id, status } = conversation;
      if (!isHandingOverLaunch(conversation)) {
        launchListedIdle.current.delete(id);
        launchHoldsSpent.current.delete(id);
        clearTimeout(launchHoldLapses.current.get(id));
        launchHoldLapses.current.delete(id);
      } else if (
        status === "failed" ||
        (status === "running" && launchListedIdle.current.has(id))
      ) {
        launchHoldsSpent.current.add(id);
      } else if (status === "idle") {
        launchListedIdle.current.add(id);
      }
    }

    // Badge first, before the empty-list bail below: an empty list must
    // still send 0 so a stale nonzero badge clears.
    const unread = computeUnreadBadgeIds(
      conversations,
      activeConversationId,
      windowFocusedRef.current,
      isConversationUnseen,
    );
    pushBadge(unread, conversations);

    if (!notificationModeReady) {
      // Seed exactly once from the first real list, then preserve that baseline
      // until the native preference resolves. Advancing it on later polls would
      // permanently lose a completion or elicitation that arrived meanwhile.
      if (conversations.length > 0 && !notificationSnapshotsSeeded.current) {
        prevStatus.current = buildStatusMap(conversations);
        prevElicitations.current = buildElicitationMap(serverRows);
        notificationSnapshotsSeeded.current = true;
      }
      return;
    }

    const idle = detectIdleTransitions(prevStatus.current, conversations);
    const newElicitations = detectNewElicitations(prevElicitations.current, serverRows);
    prevStatus.current = buildStatusMap(conversations);
    prevElicitations.current = buildElicitationMap(serverRows);

    const windowFocused = windowFocusedRef.current;
    const grantedOrNative = isNativeShell() || getNotificationPermission() === "granted";
    const timers = idleNotifyTimers.current;
    const presentIds = new Set(conversations.map((c) => c.id));
    // An inactive scope must not deliver a previously queued notification.
    for (const [id, timer] of timers) {
      if (!presentIds.has(id)) {
        clearTimeout(timer);
        timers.delete(id);
      }
    }

    // Resume cancels a pending turn-end: any session back to `running` was just
    // between steps, not finished — drop its deferred cue before it fires.
    for (const conversation of conversations) {
      if (conversation.status !== "running") continue;
      const pending = timers.get(conversation.id);
      if (pending !== undefined) {
        clearTimeout(pending);
        timers.delete(conversation.id);
      }
    }

    // Clear the "already beeped" mark for a session the user is now viewing
    // (they've dealt with it) or that dropped off the list, so a later finish
    // is allowed to beep again.
    for (const id of notifiedSessions.current) {
      if (!presentIds.has(id) || (windowFocused && id === activeConversationId)) {
        notifiedSessions.current.delete(id);
      }
    }

    // By default, a session is "actively viewed" — and thus suppressed — only
    // when the window is focused AND it's the open conversation. Desktop
    // Always mode bypasses that suppression.
    if (grantedOrNative) {
      settleHeldTurnEnds();
      for (const conversation of idle) {
        if (
          notificationModeRef.current !== "always" &&
          windowFocused &&
          conversation.id === activeConversationId
        )
          continue;
        // Skip sessions whose runner is offline. When nothing is actively
        // running, the only thing that flips a session to a terminal status is
        // the server reconciling a dead-runner session (a stale `running`
        // dropping to `failed`/`idle`) — not a real "your agent finished"
        // moment, so it must not beep. This is the phantom beep that fired
        // after the app sat idle with only stale background sessions left.
        // `undefined` connectivity is treated as online so we never
        // over-suppress a genuine completion.
        if (conversation.runner_online === false) continue;
        const id = conversation.id;
        // Already beeped for this session and the user hasn't viewed it since —
        // don't beep again for another finish (no new banner increments). This
        // is what collapses an async task's multiple turn-ends into one beep.
        if (notifiedSessions.current.has(id)) continue;
        if (isTurnEndHeld(conversation)) {
          holdTurnEnd(conversation);
          continue;
        }
        scheduleTurnEnd(conversation);
      }
      for (const conversation of newElicitations) {
        if (
          notificationModeRef.current !== "always" &&
          windowFocused &&
          conversation.id === activeConversationId
        )
          continue;
        // Same offline-runner guard: a prompt on a dead-runner session can't be
        // acted on and is almost always stale reconciliation.
        if (conversation.runner_online === false) continue;
        // "Needs response" is surfaced immediately. Drop any deferred or held
        // turn-end cue for this session — it's awaiting input, not quietly finishing.
        const pending = timers.get(conversation.id);
        if (pending !== undefined) {
          clearTimeout(pending);
          timers.delete(conversation.id);
        }
        heldTurnEnds.current.delete(conversation.id);
        notify(conversation, ELICITATION_BODY, navigate);
      }
    }
  }, [data, serverRows, navigate, activeConversationId, notificationModeReady]);
}

/**
 * Build the badge notification's tap target + descriptive text from the set of
 * unread session ids. One unread session → open it; several → open the inbox
 * when any awaits input, else the session list. `undefined` when nothing is
 * unread — the badge clears and there's no notification to make actionable.
 *
 * The title is left unset (the shell falls back to the app name) so this ambient
 * count summary stays visually distinct from the per-session event toast — which
 * titles itself with the session label — instead of looking like a duplicate
 * when both fire for the same finished session; the body carries the detail.
 *
 * Only the Android shell renders the badge as a tappable notification and reads
 * these fields; Electron/iOS paint a real icon badge and ignore them.
 */
function badgeActivationFor(
  ids: Set<string>,
  conversations: Conversation[],
): BadgeActivation | undefined {
  if (ids.size === 0) return undefined;
  if (ids.size === 1) {
    const [id] = ids;
    const conversation = conversations.find((c) => c.id === id);
    const label = conversation ? conversationDisplayLabel(conversation) : "A session";
    return { navigatePath: `/c/${id}`, body: `${label} needs your attention` };
  }
  // `/inbox` lists only sessions awaiting input, so route there only when at
  // least one counted session actually has a pending prompt; a batch that just
  // finished (unseen activity, no prompt) would otherwise land on an inbox that
  // reads "Nothing waiting on you". Fall back to the session list —
  // ?sidebar=open so phone-width shells (sidebar closed by default) actually
  // show it instead of a bare composer (see AppShell).
  const anyAwaiting = conversations.some(
    (c) => ids.has(c.id) && (c.pending_elicitations_count ?? 0) > 0,
  );
  return {
    navigatePath: anyAwaiting ? "/inbox" : "/?sidebar=open",
    body: `${ids.size} sessions need your attention`,
  };
}

/** Show one notification for a session transition; click opens the chat. */
function notify(
  conversation: Conversation,
  body: string,
  navigate: ReturnType<typeof useNavigate>,
): void {
  const path = `/c/${conversation.id}`;
  showNotification({
    title: conversationDisplayLabel(conversation),
    body,
    // Tag by id so a later update for the same session replaces its
    // toast instead of stacking duplicates.
    tag: `omnigent:session:${conversation.id}`,
    // Browser path: run navigation directly on click. Desktop shell path:
    // `navigatePath` is forwarded over IPC and routed on click instead, since
    // this closure can't cross the process boundary.
    onClick: () => navigate(path),
    navigatePath: path,
  });
}

/**
 * Notify a turn-end, using the agent's final message text as the body when
 * available. Fetches the session's last assistant text best-effort; on any
 * failure (or a turn that ended without trailing assistant text) it falls
 * back to the generic IDLE_BODY. Fire-and-forget: the toast is shown once the
 * preview resolves, so it never blocks the polling effect.
 */
function notifyWithPreview(
  conversation: Conversation,
  navigate: ReturnType<typeof useNavigate>,
  suppressed: () => boolean,
  notified: Set<string>,
): void {
  void fetchLastAssistantText(conversation.id).then((preview) => {
    if (suppressed()) {
      notified.delete(conversation.id);
      return;
    }
    notify(conversation, preview ?? IDLE_BODY, navigate);
  });
}
