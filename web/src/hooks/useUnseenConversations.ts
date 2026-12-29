// Per-user tracking of which conversations have unseen messages.
//
// The "last seen" baseline (a wall-clock second per conversation) and the
// explicit "marked unread" override live in THIS BROWSER (localStorage),
// mirrored best-effort to the server. The server's copy is in-memory and
// per-replica: under replica sharding the list/`/updates` request can land
// on a pod that never saw the user's read-state PUT, so its
// `viewer_last_seen` / `viewer_unread` fields can be null even for a
// session the user has read. The local copy is therefore the durable
// source; server values apply only with a newer revision (best-effort).
//
// A conversation is "unseen" when its server-side updated_at exceeds the
// stored baseline. A conversation with no baseline anywhere seeds to its
// updated_at at load ("read as of load") — pod-independent, so the
// automatic dot for a turn finishing after load always works, and a
// null server seed can no longer permanently disable a row's dot.

import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";

import {
  readHoldNotificationsForBackgroundWork,
  subscribeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import { withHostBackgroundTask } from "@/lib/host";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { showActionFailed } from "@/lib/actionFailedToast";
import { authenticatedFetch } from "@/lib/identity";

// Bumped whenever the local mirror is written, so in-tab subscribers (the
// sidebar rows, the dock badge) recompute unseen state right away — a PUT's
// network round-trip is too slow for a click to feel live, and the
// conversations poll is slower still.
const subscribers = new Set<() => void>();
let writeVersion = 0;

function notifySubscribers(): void {
  writeVersion += 1;
  for (const cb of subscribers) cb();
}

// Holding notifications for background work changes which rows read as unread.
if (typeof window !== "undefined") subscribeHoldNotificationsForBackgroundWork(notifySubscribers);

type LastSeenMap = Record<string, number>;

// The browser-durable read-state, hydrated from localStorage at module
// load, merged with newer server read-state, and updated optimistically on
// each mutation before the best-effort PUT lands.
let lastSeenMap: LastSeenMap = {};
const explicitlyUnread = new Set<string>();
// Server revision (epoch µs) of the newest read-state applied per
// conversation, from the list or from this tab's own PUT response.
let appliedRevision: LastSeenMap = {};
// Conversations with a PUT in flight. Server values for these are deferred: they
// can predate the local write that is still landing. A newer change aborts it.
const pendingWrites = new Map<string, AbortController>();
// Conversations changed again while their PUT was in flight, with the action to
// name if the resend fails; resent once the PUT settles.
interface QueuedWrite {
  failedAction: string | undefined;
  // Whether the resend carries `viewed: true`. Sticky: a later write without it
  // never drops a pending view.
  viewed: boolean;
}
const queuedWrites = new Map<string, QueuedWrite>();
// Whether the in-flight PUT for each conversation carries `viewed: true`, so an
// abort can hand that bit to the queued resend.
const inFlightViewed = new Map<string, boolean>();
// The highest-revision list value deferred per conversation, replayed once its PUTs settle.
const deferredSeeds = new Map<string, ReadStateSeed>();

// localStorage persistence. Best-effort everywhere: storage can be
// missing (SSR), full, or blocked — the in-memory mirror always works.
const STORAGE_KEY = "omnigent.readState.v1";
// Bound growth: keep only the newest baselines; older sessions fall back
// to the seed's read-as-of-load behavior.
const STORAGE_MAX_ENTRIES = 1000;

function hydrateNumberMap(source: unknown, target: LastSeenMap): void {
  if (typeof source !== "object" || source === null) return;
  for (const [id, value] of Object.entries(source)) {
    if (typeof value === "number") target[id] = value;
  }
}

function hydrateFromStorage(): void {
  try {
    const raw = globalThis.localStorage?.getItem(STORAGE_KEY);
    if (!raw) return;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return;
    hydrateNumberMap((parsed as { lastSeen?: unknown }).lastSeen, lastSeenMap);
    hydrateNumberMap((parsed as { revisions?: unknown }).revisions, appliedRevision);
    const unread = (parsed as { unread?: unknown }).unread;
    if (Array.isArray(unread)) {
      for (const id of unread) {
        if (typeof id === "string") explicitlyUnread.add(id);
      }
    }
  } catch {
    // Corrupt/blocked storage → start empty.
  }
}

function persistToStorage(): void {
  try {
    let entries = Object.entries(lastSeenMap);
    if (entries.length > STORAGE_MAX_ENTRIES) {
      entries = entries.sort((a, b) => b[1] - a[1]).slice(0, STORAGE_MAX_ENTRIES);
    }
    const keptIds = new Set(entries.map(([id]) => id));
    const revisions = Object.entries(appliedRevision).filter(([id]) => keptIds.has(id));
    globalThis.localStorage?.setItem(
      STORAGE_KEY,
      JSON.stringify({
        lastSeen: Object.fromEntries(entries),
        unread: [...explicitlyUnread],
        revisions: Object.fromEntries(revisions),
      }),
    );
  } catch {
    // Quota/blocked storage → in-memory state still serves this tab.
  }
}

hydrateFromStorage();

// Repeat views of an already-read session send at most one `viewed` PUT per window,
// so switching back and forth doesn't flood the server.
const VIEWED_PUT_THROTTLE_SECONDS = 3600;
// Last `viewed` PUT per conversation, in epoch seconds. In memory only.
const lastViewedPutAt = new Map<string, number>();

// Sessions already seeded from the list. Only the first seed max-merges a
// server value that has no revision; later list values apply only when their
// revision is newer, so a stale poll can't clobber a local optimistic write.
const seeded = new Set<string>();

// Until the first seed runs we don't know the server's baselines, so the
// automatic mark-seen (useMarkConversationSeen) must NOT write — a deep-link
// / reload into /c/{id} mounts ChatPage synchronously, before the list loads,
// and an early "seen" PUT would clobber an explicit unread the server is
// about to hand us. Explicit user actions still apply.
let hydrated = false;
// The persistent shell observes navigation even while the chat view is unmounted.
let conversationOpenedByNavigation: string | undefined;

export function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

/**
 * Pushes one conversation's read-state, one PUT at a time so the server gets
 * this tab's writes in order. Fire-and-forget: a failed PUT keeps the local
 * mirror until a newer server value arrives. `viewed` marks a genuine focused
 * view of the session, which the server records as the automation's access.
 */
async function syncReadState(
  conversationId: string,
  failedAction?: string,
  viewed = false,
): Promise<void> {
  if (lastSeenMap[conversationId] === undefined) return;
  const inFlight = pendingWrites.get(conversationId);
  if (inFlight) {
    // A rate-limited PUT retries its own body, so stop it; the latest state goes out next.
    // Aborting the in-flight PUT drops its `viewed` bit, so carry it into the resend.
    const previous = queuedWrites.get(conversationId);
    queuedWrites.set(conversationId, {
      failedAction,
      viewed: viewed || previous?.viewed === true || inFlightViewed.get(conversationId) === true,
    });
    inFlight.abort();
    return;
  }
  let action = failedAction;
  let sendViewed = viewed;
  for (;;) {
    const sync = new AbortController();
    pendingWrites.set(conversationId, sync);
    inFlightViewed.set(conversationId, sendViewed);
    // oxlint-disable-next-line no-await-in-loop
    await putReadState(conversationId, sync.signal, action, sendViewed);
    // Only resetReadStateForTests replaces this tab's entry while its PUT is out.
    if (pendingWrites.get(conversationId) !== sync) return;
    const next = queuedWrites.get(conversationId);
    if (next === undefined) break;
    queuedWrites.delete(conversationId);
    action = next.failedAction;
    sendViewed = next.viewed;
  }
  pendingWrites.delete(conversationId);
  inFlightViewed.delete(conversationId);
  const deferred = deferredSeeds.get(conversationId);
  deferredSeeds.delete(conversationId);
  if (deferred) seedReadState([deferred]);
}

/** PUTs the current read-state and records the revision the server assigned. */
async function putReadState(
  conversationId: string,
  signal: AbortSignal,
  failedAction: string | undefined,
  viewed: boolean,
): Promise<void> {
  const send = (withViewed: boolean) =>
    authenticatedFetch(`/v1/sessions/${encodeURIComponent(conversationId)}/read-state`, {
      method: "PUT",
      retryRateLimited: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        last_seen: lastSeenMap[conversationId],
        unread: explicitlyUnread.has(conversationId),
        ...(withViewed ? { viewed: true } : {}),
      }),
      signal,
    });
  let response: Response;
  try {
    response = await send(viewed);
    // A replica on an older release rejects the `viewed` key (422). Retry once without it,
    // so the ordinary read-state write still lands on a mixed fleet.
    if (viewed && response.status === 422 && !signal.aborted) response = await send(false);
    if (!response.ok) {
      if (failedAction && !signal.aborted) showActionFailed(failedAction, response);
      return;
    }
  } catch (error) {
    // Superseded: the newer write reports for itself. Network/auth errors keep local state.
    if (failedAction && !signal.aborted) showActionFailed(failedAction, error);
    return;
  }
  try {
    const revision = Number(response.headers.get("X-Omnigent-Read-State-Revision"));
    if (Number.isSafeInteger(revision) && revision > (appliedRevision[conversationId] ?? 0)) {
      appliedRevision[conversationId] = revision;
      persistToStorage();
    }
  } catch {
    // Header access must not interrupt best-effort synchronization.
  }
}

/** The read-state fields the seed reads off a conversation list item. */
export interface ReadStateSeed {
  id: string;
  viewer_last_seen?: number | null;
  viewer_unread?: boolean;
  viewer_read_state_revision?: number | null;
  updated_at?: number;
}

/**
 * Applies a server read-state newer than the mirror's. A newer "Mark as
 * unread" pins the server's baseline and flag; a newer read clears the flag
 * and only raises the baseline, so it never lights a dot this device cleared.
 *
 * @returns Whether the visible read-state changed.
 */
function adoptServerReadState(
  conversationId: string,
  server: number | undefined,
  unread: boolean,
): boolean {
  const local = lastSeenMap[conversationId];
  let baseline = local;
  if (server !== undefined) {
    baseline = unread || local === undefined ? server : Math.max(local, server);
  }
  if (baseline !== undefined) lastSeenMap[conversationId] = baseline;
  const wasUnread = explicitlyUnread.has(conversationId);
  if (unread) explicitlyUnread.add(conversationId);
  else explicitlyUnread.delete(conversationId);
  return baseline !== local || wasUnread !== unread;
}

/**
 * Max-merges a server read-state that carries no revision into the mirror on
 * a conversation's first seed: last-seen is monotonic, so the higher baseline
 * is safe to keep, and a server unread flag is added.
 *
 * @returns Whether the visible read-state changed.
 */
function mergeUnrevisionedReadState(conv: ReadStateSeed, server: number | undefined): boolean {
  const local = lastSeenMap[conv.id];
  const baseline =
    local !== undefined && server !== undefined ? Math.max(local, server) : (local ?? server);
  let changed = false;
  if (baseline !== undefined && baseline !== local) {
    lastSeenMap[conv.id] = baseline;
    changed = true;
  }
  if (conv.viewer_unread && !explicitlyUnread.has(conv.id)) {
    explicitlyUnread.add(conv.id);
    changed = true;
  }
  return changed;
}

/**
 * Adopts newer-revision server state, defers values during an in-flight PUT,
 * and max-merges revisionless values on first seed only. A session with no
 * baseline seeds to its `updated_at`; the first call flips {@link hydrated}.
 */
export function seedReadState(conversations: readonly ReadStateSeed[]): void {
  let changed = false;
  let revisionsChanged = false;
  for (const conv of conversations) {
    const revision = conv.viewer_read_state_revision;
    if (pendingWrites.has(conv.id)) {
      const heldRevision = deferredSeeds.get(conv.id)?.viewer_read_state_revision;
      if (
        typeof heldRevision !== "number" ||
        (typeof revision === "number" && revision >= heldRevision)
      ) {
        deferredSeeds.set(conv.id, conv);
      }
      continue;
    }
    const firstSeed = !seeded.has(conv.id);
    seeded.add(conv.id);
    const server = typeof conv.viewer_last_seen === "number" ? conv.viewer_last_seen : undefined;
    if (typeof revision === "number") {
      const applied = appliedRevision[conv.id];
      if (applied === undefined || revision > applied) {
        appliedRevision[conv.id] = revision;
        revisionsChanged = true;
        if (adoptServerReadState(conv.id, server, conv.viewer_unread === true)) changed = true;
      }
    } else if (firstSeed && mergeUnrevisionedReadState(conv, server)) {
      changed = true;
    }
    if (firstSeed && lastSeenMap[conv.id] === undefined && typeof conv.updated_at === "number") {
      lastSeenMap[conv.id] = conv.updated_at;
      changed = true;
    }
  }
  if (!hydrated) {
    hydrated = true;
    changed = true;
  }
  if (changed || revisionsChanged) persistToStorage();
  if (changed) notifySubscribers();
}

/**
 * Seeds the read-state mirror from the conversation list once it loads.
 * Pass `undefined` while the list query is still loading: until a real
 * (possibly empty) list arrives we must NOT seed or flip `hydrated`, or the
 * transient empty list on a deep-link/reload would release the mark-seen
 * gate before the server's `viewer_*` read-state is known — clobbering a
 * cross-device unread (the very race the gate guards). The persistent shell
 * passes its active conversation to distinguish navigation from a chat reload.
 */
export function useSeedReadState(
  conversations: readonly ReadStateSeed[] | undefined,
  activeConversationId?: string,
): void {
  const previousConversationId = useRef(activeConversationId);
  useLayoutEffect(() => {
    if (previousConversationId.current !== activeConversationId) {
      conversationOpenedByNavigation = activeConversationId;
      previousConversationId.current = activeConversationId;
    }
  }, [activeConversationId]);
  useEffect(() => {
    if (conversations === undefined) return;
    seedReadState(conversations);
  }, [conversations]);
}

/**
 * Test-only: reset the module-level read-state mirror so it doesn't leak
 * between tests (the mirror is intentionally module-scoped, not React state).
 * Not used in production.
 */
export function resetReadStateForTests(): void {
  for (const sync of pendingWrites.values()) sync.abort();
  lastSeenMap = {};
  explicitlyUnread.clear();
  appliedRevision = {};
  pendingWrites.clear();
  queuedWrites.clear();
  lastViewedPutAt.clear();
  deferredSeeds.clear();
  inFlightViewed.clear();
  seeded.clear();
  hydrated = false;
  conversationOpenedByNavigation = undefined;
  try {
    globalThis.localStorage?.removeItem(STORAGE_KEY);
  } catch {
    // Storage unavailable in this test environment — nothing to clear.
  }
}

/**
 * Clears the explicit-unread override for a conversation, re-enabling
 * automatic mark-seen. Called when the user genuinely (re)opens a thread,
 * since opening it *is* reading it. Notifies subscribers and syncs the
 * cleared state to the server when it actually removed an override.
 */
export function clearUnreadOverride(conversationId: string): void {
  if (explicitlyUnread.delete(conversationId)) {
    persistToStorage();
    notifySubscribers();
    void syncReadState(conversationId);
  }
}

/**
 * True when the user explicitly marked this conversation unread (and hasn't
 * reopened it since). Callers use this to lift the *active-row* dot
 * suppression — flagging the thread you're viewing shows the dot at once. It
 * does NOT lift the running-status suppression: a working session's dot still
 * waits for the turn to finish (see the dot condition in Sidebar's
 * ConversationRow).
 */
export function isExplicitlyUnread(conversationId: string): boolean {
  return explicitlyUnread.has(conversationId);
}

// `atSeconds` lets callers anchor the baseline to a server timestamp
// (e.g. a PATCH response's `updated_at`) instead of the client's wall
// clock — used to dismiss self-initiated `updated_at` bumps like a
// rename, which would otherwise flag the conversation unseen because
// the server's new updated_at can land slightly past the client's
// nowSeconds() under clock skew.
export function markConversationSeen(
  conversationId: string,
  atSeconds?: number,
  options: { viewed?: boolean } = {},
): void {
  // A conversation the user explicitly marked unread stays unread until they
  // reopen it (which clears the override first). This guards every caller —
  // the automatic active-view marks and the self-action anchors
  // (rename / archive / move) alike.
  if (explicitlyUnread.has(conversationId)) return;
  // Before hydrate resolves we don't have the server's baselines; writing
  // now could clobber an explicit unread we're about to load (the reload
  // race). Explicit user actions below are exempt — they reflect intent.
  if (!hydrated) return;
  const baseline = atSeconds ?? nowSeconds();
  const stored = lastSeenMap[conversationId];
  // Decided on the wall clock before the baseline check: a refocus a few seconds later
  // moves `baseline` past `stored`, and must not re-send `viewed` for every focus.
  const nowSec = nowSeconds();
  const last = lastViewedPutAt.get(conversationId);
  const sendViewed =
    options.viewed === true && (last === undefined || nowSec - last >= VIEWED_PUT_THROTTLE_SECONDS);
  if (stored !== undefined && stored >= baseline) {
    // Already read: only a view outside the throttle window records the access.
    if (sendViewed) {
      lastViewedPutAt.set(conversationId, nowSec);
      void syncReadState(conversationId, undefined, true);
    }
    return;
  }
  if (sendViewed) lastViewedPutAt.set(conversationId, nowSec);
  lastSeenMap[conversationId] = baseline;
  persistToStorage();
  notifySubscribers();
  void syncReadState(conversationId, undefined, sendViewed);
}

/**
 * Seed just below the conversation timestamp without setting an explicit-unread
 * override, so opening the conversation clears it. A read at or after
 * `updatedAt` is newer than this completion and is kept.
 */
export function seedRunUnreadBaseline(conversationId: string, updatedAt: number): void {
  const stored = lastSeenMap[conversationId];
  if (stored !== undefined && stored >= updatedAt) return;
  lastSeenMap[conversationId] = updatedAt - 1;
  persistToStorage();
  notifySubscribers();
}

/**
 * Unread state for a conversation whose read state the server sent outside the
 * session list, e.g. with an automation's run history. Uses the sidebar's merge:
 * the newer of this client's and the server's last-seen. When this client has
 * read state, the server's unread flag is ignored: it may predate a read made
 * here since that snapshot. Without local read state, the flag applies.
 */
export function isConversationUnread(
  conversationId: string,
  updatedAt: number,
  status: string | undefined,
  server: { lastSeen: number | null; unread: boolean | null },
): boolean {
  if (explicitlyUnread.has(conversationId)) return true;
  const local = lastSeenMap[conversationId];
  const serverLastSeen = server.lastSeen ?? undefined;
  if (local === undefined) {
    return server.unread === true || isUnseenSince(serverLastSeen, updatedAt, status);
  }
  const baseline = serverLastSeen === undefined ? local : Math.max(local, serverLastSeen);
  return isUnseenSince(baseline, updatedAt, status);
}

/**
 * Forces a conversation back to "unseen" — the inverse of
 * {@link markConversationSeen}, backing the kebab's "Mark as unread".
 * The dot's condition is `updated_at > stored`, so the baseline is
 * pinned just below the conversation's current `updated_at` (rather
 * than cleared — a missing entry reads as *seen*, not unseen). The
 * row's status still gates the dot: a "running" session won't surface
 * it until the turn finishes.
 *
 * Setting {@link explicitlyUnread} keeps the flag from being instantly
 * undone by the automatic mark-seen on the *active* thread (navigation
 * away, polls, focus) — so marking the conversation you're looking at
 * sticks. Both the baseline and the override are synced to the server, so
 * the flag also survives a reload and shows on the user's other devices.
 */
export function markConversationUnread(conversationId: string, updatedAt: number): void {
  explicitlyUnread.add(conversationId);
  lastSeenMap[conversationId] = updatedAt - 1;
  persistToStorage();
  notifySubscribers();
  void syncReadState(conversationId, "sync the unread mark");
}

/**
 * Marks a conversation read on explicit user action — the inverse of
 * {@link markConversationUnread}, backing the row menu's and bulk bar's
 * "Mark as read". Clears the explicit-unread override first (it would
 * otherwise veto the baseline write), then anchors the baseline at or above
 * the row's `updated_at` so the dot clears even when the server clock leads
 * the client. Explicit intent, so unlike {@link markConversationSeen} it is
 * exempt from the hydration gate.
 */
export function markConversationRead(conversationId: string, updatedAt: number): void {
  const hadOverride = explicitlyUnread.delete(conversationId);
  const baseline = Math.max(nowSeconds(), updatedAt);
  const stored = lastSeenMap[conversationId];
  const advanced = stored === undefined || stored < baseline;
  if (advanced) lastSeenMap[conversationId] = baseline;
  if (!hadOverride && !advanced) return;
  persistToStorage();
  notifySubscribers();
  void syncReadState(conversationId, "sync the read mark");
}

/**
 * Subscribes the caller to read-state mirror writes and returns the current
 * write version, so a component re-renders (and recomputes
 * `isConversationUnseen`) the instant the user marks a row read/unread — not
 * on the next conversations poll. When disabled, returns 0 without subscribing.
 */
export function useUnseenTick(enabled = true): number {
  const version = () => (enabled ? writeVersion : 0);
  return useSyncExternalStore(
    (onChange) => {
      if (!enabled) return () => {};
      subscribers.add(onChange);
      return () => subscribers.delete(onChange);
    },
    version,
    version,
  );
}

export function useConversationReadState(
  conversationId: string,
  updatedAt: number,
  status: string | undefined,
): { unseen: boolean; explicitlyUnread: boolean } {
  // The hold preference bit re-renders memoized rows whose unread dot it gates.
  const read = () =>
    (isConversationUnseen(conversationId, updatedAt, status) ? 1 : 0) |
    (isExplicitlyUnread(conversationId) ? 2 : 0) |
    (readHoldNotificationsForBackgroundWork() ? 4 : 0);
  const state = useSyncExternalStore(
    (onChange) => {
      subscribers.add(onChange);
      return () => subscribers.delete(onChange);
    },
    read,
    read,
  );
  return {
    unseen: (state & 1) !== 0,
    explicitlyUnread: (state & 2) !== 0,
  };
}

/**
 * A conversation is "unseen" only when (a) the agent has finished
 * a turn — status is "idle" or "failed", not "running" — and
 * (b) the conversation's updated_at exceeds the wall-clock time the
 * user last had it open. This avoids false positives from the
 * user's own message sends and in-flight processing bumps.
 */
export function isConversationUnseen(
  conversationId: string,
  updatedAt: number,
  status: string | undefined,
): boolean {
  return isUnseenSince(lastSeenMap[conversationId], updatedAt, status);
}

/** True when this client read the conversation at or after `updatedAt` (and it isn't marked unread). */
export function hasSeenSince(conversationId: string, updatedAt: number): boolean {
  if (explicitlyUnread.has(conversationId)) return false;
  const baseline = lastSeenMap[conversationId];
  return baseline !== undefined && baseline >= updatedAt;
}

function isUnseenSince(
  baseline: number | undefined,
  updatedAt: number,
  status: string | undefined,
): boolean {
  if (status === "running" || status === undefined) return false;
  if (baseline === undefined) return false;
  return updatedAt > baseline;
}

/** True when the app window currently has focus (SSR-safe default true). */
function windowHasFocus(): boolean {
  if (typeof document === "undefined") return true;
  return typeof document.hasFocus === "function" ? document.hasFocus() : true;
}

/**
 * Marks the active conversation as seen on mount, on every poll
 * refresh (updatedAt change keeps the stored time fresh), on the
 * window regaining focus, and on cleanup (navigation away).
 * Wall-clock time is stored so any server-side update that happened
 * while the user was viewing is captured, even if the conversations
 * poll hadn't picked it up yet.
 *
 * Every mark is gated on the window having focus: a thread open in a
 * blurred window is NOT being read, so a turn finishing there must
 * stay unseen (the dock badge counts it) until focus returns. The
 * focus listener covers the return path — refocusing while the
 * thread is open marks it seen at that moment.
 */
export function useMarkConversationSeen(
  conversationId: string | undefined,
  updatedAt: number | undefined,
): void {
  const hasUpdatedAt = updatedAt !== undefined;
  // The server rejects `viewed` (422) when it doesn't track access, so only send it when the
  // feature is on. Without the flag, a focus mark is the plain mark it always was.
  const trackViewed = isFeatureEnabled(useServerInfo(), "automation_stale_tips");
  // Opening a thread is reading it, so clear any explicit-unread
  // override before the mark-seen below runs (and runs first, so
  // markConversationSeen isn't no-op'd by a stale override). Keyed on
  // the id alone: a poll bumping `updatedAt` while the thread stays
  // open must NOT re-clear an override the user just set on it.
  //
  // Preserve unread on a real page load/reload, but not when navigating from
  // another page mounts a fresh chat view. The shell distinguishes that open
  // from a reload even when the previous page had no chat mounted.
  const isInitialMount = useRef(true);
  useEffect(() => {
    const wasInitial = isInitialMount.current;
    isInitialMount.current = false;
    if (!conversationId) return;
    if (wasInitial && conversationOpenedByNavigation !== conversationId) return;
    if (conversationOpenedByNavigation === conversationId)
      conversationOpenedByNavigation = undefined;
    clearUnreadOverride(conversationId);
  }, [conversationId]);

  // Opening or switching to a session is a genuine view. Only this first mark
  // sends `viewed`: a poll bumping `updatedAt` is not the user looking at it.
  // Runs once the list has given us `updatedAt` so the baseline is accurate.
  const viewedUpdatedAt = useRef(updatedAt);
  useLayoutEffect(() => {
    viewedUpdatedAt.current = updatedAt;
  }, [updatedAt]);
  useEffect(() => {
    const viewedAt = viewedUpdatedAt.current;
    if (!trackViewed || !conversationId || viewedAt === undefined) return;
    if (windowHasFocus()) {
      markConversationSeen(conversationId, Math.max(nowSeconds(), viewedAt), { viewed: true });
    }
  }, [conversationId, hasUpdatedAt, trackViewed]);

  useEffect(() => {
    if (!conversationId || updatedAt === undefined) return;
    // Anchor at or above the updated_at being viewed: a server clock that
    // leads the client must not leave a just-read turn reading as unseen
    // (updated_at > client wall clock). Wall clock still wins when it's
    // ahead, capturing an update the poll hasn't picked up yet.
    const markIfFocused = () => {
      if (windowHasFocus()) markConversationSeen(conversationId, Math.max(nowSeconds(), updatedAt));
    };
    markIfFocused();
    // Regaining focus while the session is displayed is a genuine view.
    const markViewedOnFocus = withHostBackgroundTask("focus_refresh", () => {
      if (windowHasFocus()) {
        markConversationSeen(
          conversationId,
          Math.max(nowSeconds(), updatedAt),
          trackViewed ? { viewed: true } : {},
        );
      }
    });
    window.addEventListener("focus", markViewedOnFocus);
    return () => {
      window.removeEventListener("focus", markViewedOnFocus);
      // Navigation away normally happens via user interaction (focused);
      // an unmount in a blurred window (e.g. the session deleted from
      // another client) must not silently mark the thread read.
      markIfFocused();
    };
  }, [conversationId, updatedAt, trackViewed]);
}
