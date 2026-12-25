// When the catalog asks hosts about pull requests, and in which calls. Surfaces say what they
// show; the scheduler coalesces what's due into one call per session host at a time, cold-fills
// what was never seen and revalidates the rest, within 6 calls a minute per reader across tabs.

import { PullRequestListField } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";
import {
  automaticReadsAllowed,
  automaticReadsResumeAt,
  type AutomaticReadPacers,
} from "@/lib/githubAutomaticReads";
import { githubCooldownKey, githubCooldowns } from "@/lib/githubCooldown";
import { githubPollFocus } from "@/lib/githubPollFocus";
import { githubReadBudgets } from "@/lib/githubReadBudget";
import { parseCodeHostPullRequestUrl } from "@/lib/codeHosts";

import {
  answerRows,
  answerStamp,
  recordColdFillRow,
  recordRevalidateRow,
  type AnswerStamp,
  type RowOutcome,
  type SentValidators,
} from "./answers";
import type { PullRequestMetadataClient } from "./client";
import {
  browserChannel,
  memoryRateWindow,
  RATE_WINDOW_MS,
  type ChannelFactory,
  type LeaderLocks,
  type RateWindow,
  type ReleaseLock,
  type SchedulerChannel,
} from "./leadership";
import {
  BACKSTOP_MS,
  confirmationInterval,
  DUE_STEP_MS,
  HOVER_COOLDOWN_MS,
  IDLE_AFTER_MS,
  readsCi,
  roundDue,
  type Activity,
} from "./pacing";
import {
  COLD_FILL_CAPABILITY,
  REVALIDATE_CAPABILITY,
  type ListStatsCall,
  type MetadataTransport,
  type ValidatorsInit,
} from "./transport";
import type { CatalogEntry, CatalogField, PullRequestMetadata } from "./types";

export const CALLS_PER_READER_PER_MINUTE = 6;
/** Per tab, where tabs can't elect a leader to share one window. */
export const CALLS_PER_TAB_WITHOUT_LOCKS = 2;
export const MAX_PULL_REQUESTS_PER_CALL = 25;
/** A host answering without naming a login this many times in a row reads as before. */
export const UNRESOLVED_STRIKES = 3;
/** A forwarded key the leader hasn't heard again for this long is dropped. */
const FORWARDED_TTL_MS = 2 * RATE_WINDOW_MS;
/** A cold fill that failed or was deferred is tried again no sooner than this. */
const COLD_RETRY_MS = 60_000;
export const SCHEDULER_CHANNEL = "omnigent-pr-metadata-scheduler";
/** Wants made within this long of each other go in one pass, as a page first paints. */
export const FIRST_COALESCE_MS = 50;
/** And within this long, after the first pass. */
export const COALESCE_MS = 250;
/** Hovers within this long of each other go in one call. */
export const HOVER_COALESCE_MS = 1000;
/** A hidden tab that hasn't heard a leader for this long may lead. */
const LEADER_SILENCE_MS = 30_000;

/** A pull request a surface shows, on one session's host. */
export interface Target {
  sessionId: string;
  githubHost: string;
  url: string;
}

export interface Need {
  fields: readonly CatalogField[];
  /** visible: on screen; near: rendered or about to be; background: kept warm only. */
  visibility: "visible" | "near" | "background";
}

export interface ActivitySource {
  current: () => Activity;
  subscribe: (listener: () => void) => () => void;
}

export interface SchedulerOptions {
  client: PullRequestMetadataClient;
  transport: MetadataTransport;
  /** The flag, re-read before every call. */
  enabled: () => boolean;
  activity?: ActivitySource;
  /** Web Locks, or null to schedule this tab alone. */
  locks?: LeaderLocks | null;
  channel?: ChannelFactory;
  now?: () => number;
  /** This tab's id among the namespace's tabs. */
  tabId?: string;
  /** GitHub's budgets, cooldowns and the unfocused pause; by default the app's own. */
  pacers?: AutomaticReadPacers;
}

type Mode = "cold_fill" | "revalidate";

interface TargetState {
  target: Target;
  /** `owner/repo`, which names the reader a cooldown is kept for. */
  repository: string | null;
  needs: Map<number, Need>;
  /**
   * Forwarded by another tab, until it expires unless resent, with the metadata capabilities
   * that tab's route for the session lists: this tab may never have opened the session.
   */
  forwarded?: { need: Need; expiresAt: number; served: ReadonlySet<string> };
  prefetch?: Need;
  refresh: boolean;
  refreshWaiters: (() => void)[];
  /** When this tab started tracking the key, on the browser's clock. */
  trackedAt: number;
  askedAt?: number;
  /** When this tab last asked the host to read CI, on the browser's clock. */
  ciAskedAt?: number;
  /** The last CI read was held back or failed, so the next confirmation asks again. */
  ciOwed?: boolean;
  /**
   * How many reads in a row found CI pending for `head`, which paces the next one. A hint this
   * tab keeps: a new leader or a reload starts again at 3 minutes.
   */
  pending: { head?: string; reads: number };
  /**
   * A revalidation showed the pull request updated or its requested reviewers change: someone
   * may have reviewed. Revalidation doesn't read review states, so a cold fill does. A hint
   * this tab keeps; the hourly backstop covers one lost to a reload or a new leader.
   */
  reviewsDue?: boolean;
  /** When this tab last recorded review states with a cold fill, on the browser's clock. */
  reviewsReadAt?: number;
  /** The call in flight for it asked for review states. */
  reviewsAsked?: boolean;
  /** A review re-read that recorded nothing is retried no sooner than this. */
  reviewsRetryAt?: number;
  coldTriedAt?: number;
  inFlight: boolean;
  /** The user hovered it: this tab reads it soon, with a revalidation, unless a read does. */
  hovered?: boolean;
  /** When this tab last recorded an answer for it, on the browser's clock. */
  recordedAt?: number;
}

interface HostState {
  strikes: number;
  disabled: boolean;
  clock?: { bootId: string; hostId: string; maxReadAt: number };
}

type ForwardedKey = Target & { need: Need; refresh: boolean; served: string[] };

type ChannelMessage =
  | { type: "leader"; namespace: string; tabId: string; visible: boolean }
  | { type: "want-leader"; namespace: string; tabId: string }
  | { type: "stepped-down"; namespace: string; tabId: string }
  | { type: "keys"; namespace: string; tabId: string; keys: ForwardedKey[] };

const FIELD_REQUESTS: Partial<Record<CatalogField, PullRequestListField>> = {
  title: PullRequestListField.TITLE,
  author: PullRequestListField.AUTHOR,
  reviewers: PullRequestListField.REVIEWERS,
  reviews: PullRequestListField.REVIEWERS,
  labels: PullRequestListField.LABELS,
};

/**
 * Whether GitHub rate-limited this row's login: the row says so, or one of its groups does,
 * or the answer does and the row was held back by it (or the call read as that one login).
 */
function rowRateLimited(
  row: Record<string, unknown>,
  answerLimited: boolean,
  onlyLogin: boolean,
): boolean {
  if (row.rate_limited === true) return true;
  const groups = ["pull", "ci"].map((name) => row[name]);
  const record = (value: unknown) =>
    typeof value === "object" && value !== null ? (value as Record<string, unknown>) : null;
  if (groups.some((group) => record(group)?.rate_limited === true)) return true;
  if (!answerLimited) return false;
  const heldBack =
    row.status === "deferred" ||
    row.status === "failed" ||
    groups.some((group) => record(group)?.deferred === true);
  return heldBack || onlyLogin;
}

/** A host answer's `rate_limit` as the read budget keeps it: per resource, reset in epoch ms. */
function rateLimitBudgets(
  value: unknown,
): { resource: "core" | "graphql"; limit: number; remaining: number; resetAt: number }[] {
  if (typeof value !== "object" || value === null) return [];
  const budgets = [];
  for (const resource of ["core", "graphql"] as const) {
    const item = (value as Record<string, unknown>)[resource] as
      Record<string, unknown> | undefined;
    const { limit, remaining, reset } = item ?? {};
    if (typeof limit === "number" && typeof remaining === "number" && typeof reset === "number")
      // GitHub's reset is in epoch seconds.
      budgets.push({ resource, limit, remaining, resetAt: reset * 1000 });
  }
  return budgets;
}

/**
 * When anything in `entry` was last read or confirmed, on the host's clock; 0 for never. A
 * mutation's answer isn't a read of the whole entry, so it doesn't count.
 */
function newestReadStamp(entry: CatalogEntry): number {
  return Math.max(
    0,
    ...Object.values(entry.setAt)
      .filter((stamp) => stamp.source === "read")
      .map((stamp) => stamp.readAt),
    ...Object.values(entry.confirmedAt),
  );
}

function targetKey(target: Target): string {
  return JSON.stringify([
    target.sessionId,
    target.githubHost.toLowerCase(),
    target.url.toLowerCase(),
  ]);
}

function readerKey(target: Target): string {
  return JSON.stringify([target.sessionId, target.githubHost.toLowerCase()]);
}

/**
 * The document's visibility and the person's last input. Listeners hear the tab shown or
 * hidden, and input that ends an idle spell, when an idle tab's held reads may go again.
 */
const documentActivity = (): ActivitySource => {
  let lastInput = Date.now();
  const listeners = new Set<() => void>();
  const notify = () => {
    for (const listener of listeners) listener();
  };
  const onInput = () => {
    const wasIdle = Date.now() - lastInput >= IDLE_AFTER_MS;
    lastInput = Date.now();
    if (wasIdle) notify();
  };
  const onVisibility = notify;
  return {
    current: () => ({
      visible: typeof document === "undefined" || document.visibilityState !== "hidden",
      idleMs: Date.now() - lastInput,
    }),
    subscribe: (listener) => {
      if (listeners.size === 0 && typeof window !== "undefined") {
        window.addEventListener("pointerdown", onInput);
        window.addEventListener("keydown", onInput);
        // Scrolling back to a list by wheel or trackpad is input too.
        window.addEventListener("wheel", onInput, { passive: true });
        document.addEventListener("visibilitychange", onVisibility);
      }
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
        if (listeners.size === 0 && typeof window !== "undefined") {
          window.removeEventListener("pointerdown", onInput);
          window.removeEventListener("keydown", onInput);
          window.removeEventListener("wheel", onInput);
          document.removeEventListener("visibilitychange", onVisibility);
        }
      };
    },
  };
};

/**
 * The pending-CI reads for the pull request's head after a read: none for a new head, once CI
 * isn't pending for the current head, or when this read is the first to find it pending (as
 * after a rerun on the same head); one more when this read observed CI still pending for it;
 * unchanged when it didn't observe CI (held back, failed or not asked).
 */
function pendingAfter(
  previous: { head?: string; reads: number },
  before: PullRequestMetadata | undefined,
  after: PullRequestMetadata | undefined,
  observedCi: boolean,
): { head?: string; reads: number } {
  const head = after?.headSha;
  // A head this tab hasn't seen read pending for yet counts from this read; a new one restarts.
  if (previous.head !== undefined && previous.head !== head) return { head, reads: 0 };
  if (after?.ci?.rollup !== "pending" || after.ci.headSha !== head) return { head, reads: 0 };
  const wasPending = before?.ci?.rollup === "pending" && before.ci.headSha === head;
  if (!wasPending) return { head, reads: 0 };
  return { head, reads: observedCi ? previous.reads + 1 : previous.reads };
}

/** Requested reviewers as a set: GitHub may list the same ones in another order. */
function reviewerSet(reviewers: PullRequestMetadata["requestedReviewers"]): string | undefined {
  return reviewers
    ?.map(({ kind, login }) => `${kind}:${login.toLowerCase()}`)
    .sort()
    .join(",");
}

export class PullRequestMetadataScheduler {
  private readonly options: SchedulerOptions;
  private readonly client: PullRequestMetadataClient;
  private readonly now: () => number;
  private readonly activity: ActivitySource;
  private readonly tabId: string;
  private readonly targets = new Map<string, TargetState>();
  private readonly hosts = new Map<string, HostState>();
  private readonly inFlight = new Set<string>();
  /** Repositories whose REST and GraphQL rollups disagreed, by session host and name. */
  private readonly memoryWindow: RateWindow;
  private readonly pacers: AutomaticReadPacers;
  private coalesceTimer: ReturnType<typeof setTimeout> | null = null;
  private passes = 0;
  private role: "leader" | "forwarder" | "solo";
  private release: ReleaseLock | null = null;
  private channel: SchedulerChannel | null = null;
  private leaderVisible = true;
  /** When this tab last heard of a leader, itself included when it stepped down. */
  private leaderHeardAt: number | null = null;
  private stepDownAsked = false;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private pumping = false;
  private pumpAgain = false;
  private closed = false;
  private nextNeed = 1;
  private hoverTimer: ReturnType<typeof setTimeout> | null = null;
  /** When the hover timer fires, on this tab's clock. */
  private hoverTimerAt: number | null = null;
  private readonly stopActivity: () => void;
  private readonly stopPacers: () => void;
  private readonly hostListeners = new Set<() => void>();

  constructor(options: SchedulerOptions) {
    this.options = options;
    this.client = options.client;
    this.now = options.now ?? Date.now;
    this.activity = options.activity ?? documentActivity();
    this.tabId = options.tabId ?? globalThis.crypto.randomUUID();
    // A memory-only catalog (no stable server, no known viewer, or nothing kept on this
    // device) runs alone: tabs on one origin may read different servers and viewers, so it
    // joins no channel and takes no lock, and counts its calls in its own window.
    const locks = options.locks && this.client.namespace ? options.locks : null;
    this.role = locks ? "forwarder" : "solo";
    // A leader's own window backs its shared one; a tab without locks for a kept catalog
    // shares the reader's minute with its other tabs blind, so it takes fewer.
    this.memoryWindow = memoryRateWindow(
      !locks && this.client.namespace ? CALLS_PER_TAB_WITHOUT_LOCKS : CALLS_PER_READER_PER_MINUTE,
    );
    if (locks) this.channel = (options.channel ?? browserChannel)(SCHEDULER_CHANNEL);
    if (this.channel) this.channel.onmessage = (event) => void this.receive(event.data);
    this.stopActivity = this.activity.subscribe(() => this.onActivity());
    this.pacers = options.pacers ?? {
      budgets: githubReadBudgets,
      cooldowns: githubCooldowns,
      focus: githubPollFocus,
      now: Date.now,
    };
    // A budget refilling, a cooldown ending or the window regaining focus lets held keys go.
    const stops = [
      this.pacers.budgets.subscribe(() => this.onPacers()),
      this.pacers.cooldowns.subscribe(() => this.onPacers()),
      this.pacers.focus.subscribe(() => this.onPacers()),
    ];
    this.stopPacers = () => {
      for (const stop of stops) stop();
    };
  }

  /**
   * Count a call for `key` in the namespace's IndexedDB record, which every tab and a new leader
   * share, read from the client's store as it is now. A tab on its own, a memory-only catalog,
   * a store another tab closed, or a reservation that throws counts in this tab's window.
   */
  private async reserve(key: string, at = this.now()): Promise<boolean> {
    const store = this.client.persistentStore;
    if (this.role !== "solo" && store && !store.isClosed) {
      try {
        const allowed = await store.reserveCall(
          key,
          at,
          CALLS_PER_READER_PER_MINUTE,
          RATE_WINDOW_MS,
        );
        // Counted here too, so falling back to this tab's window keeps the minute's count.
        if (allowed) await this.memoryWindow.reserve(key, at);
        return allowed;
      } catch {
        // Fall through: the call still counts, here.
      }
    }
    return this.memoryWindow.reserve(key, at);
  }

  /** Give back a slot reserved at `at` for a call that won't go, wherever it was counted. */
  private async releaseSlot(key: string, at: number): Promise<void> {
    this.memoryWindow.release(key, at);
    const store = this.client.persistentStore;
    if (store && !store.isClosed) await store.releaseCall(key, at).catch(() => {});
  }

  private get namespace(): string {
    return this.client.namespace?.id ?? "memory";
  }

  /** Show `target` with `need` until the returned function is called. */
  want(target: Target, need: Need): () => void {
    const state = this.state(target);
    const id = this.nextNeed++;
    state.needs.set(id, need);
    this.schedule();
    return () => {
      state.needs.delete(id);
      this.drop(state);
    };
  }

  /** Read `target`'s fields once, as a nearby row would, if the catalog has none. */
  prefetch(target: Target, fields: readonly CatalogField[]): void {
    this.state(target).prefetch = { fields, visibility: "near" };
    this.schedule();
  }

  /** The user asked: confirm these now, merged pull requests included, within the cap. */
  refresh(targets: readonly Target[]): Promise<void> {
    const done = targets.map(
      (target) =>
        new Promise<void>((resolve) => {
          const state = this.state(target);
          state.refresh = true;
          state.refreshWaiters.push(resolve);
        }),
    );
    // The user asked: no coalescing wait.
    this.schedule(true);
    return Promise.all(done).then(() => undefined);
  }

  /** Whether the session's host answered without a login too often, or without stamps. */
  hostDisabled(sessionId: string): boolean {
    return this.hosts.get(sessionId)?.disabled === true;
  }

  /** Called when a host turns the catalog off for its session. */
  subscribeHosts(listener: () => void): () => void {
    this.hostListeners.add(listener);
    return () => this.hostListeners.delete(listener);
  }

  close(): void {
    this.closed = true;
    if (this.hoverTimer) clearTimeout(this.hoverTimer);
    this.hoverTimer = null;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (this.coalesceTimer) clearTimeout(this.coalesceTimer);
    this.coalesceTimer = null;
    this.stopActivity();
    this.stopPacers();
    this.channel?.close();
    this.channel = null;
    this.release?.();
    this.release = null;
    for (const state of this.targets.values()) for (const waiter of state.refreshWaiters) waiter();
    this.targets.clear();
  }

  private state(target: Target): TargetState {
    const key = targetKey(target);
    let state = this.targets.get(key);
    if (!state) {
      const parsed = parseCodeHostPullRequestUrl(target.url, [target.githubHost]);
      state = {
        target,
        repository: parsed?.repository ?? null,
        needs: new Map(),
        refresh: false,
        refreshWaiters: [],
        trackedAt: this.now(),
        pending: { reads: 0 },
        inFlight: false,
      };
      this.targets.set(key, state);
    }
    return state;
  }

  /**
   * The user rested on these shown rows. This tab reads each one it keeps soon, with others
   * hovered within a second in one conditional REST call that asks no CI, unless it recorded an
   * answer for it within a minute. Any read of the row answers the hover; a failed one drops it.
   * Hovers are never forwarded: another tab may read the same row. A hidden tab takes none.
   */
  hover(targets: readonly Target[]): void {
    if (!this.activity.current().visible) return;
    const now = this.now();
    let queued = false;
    for (const target of targets) {
      const state = this.targets.get(targetKey(target));
      // A read already out answers it.
      if (!state || state.inFlight || this.hostDisabled(target.sessionId)) continue;
      if (this.answeredRecently(state, now)) continue;
      state.hovered = true;
      queued = true;
    }
    if (queued) this.scheduleHovers(HOVER_COALESCE_MS);
  }

  /** A budget refilling, a cooldown ending or the window's focus: held keys and hovers may go. */
  private onPacers(): void {
    this.schedule();
    this.scheduleHoversIfQueued();
  }

  private scheduleHoversIfQueued(): void {
    if ([...this.targets.values()].some((state) => state.hovered)) this.scheduleHovers(0);
  }

  /** Send the hovers `delay` from now, or sooner where the timer already fires sooner. */
  private scheduleHovers(delay: number): void {
    if (this.closed) return;
    const at = this.now() + delay;
    if (this.hoverTimer && this.hoverTimerAt !== null && this.hoverTimerAt <= at) return;
    if (this.hoverTimer) clearTimeout(this.hoverTimer);
    this.hoverTimerAt = at;
    this.hoverTimer = setTimeout(() => {
      this.hoverTimer = null;
      this.hoverTimerAt = null;
      void this.sendHovers();
    }, delay);
  }

  /** Whether this tab recorded an answer for it within a hover's cooldown. */
  private answeredRecently(state: TargetState, now: number): boolean {
    return state.recordedAt !== undefined && now - state.recordedAt < HOVER_COOLDOWN_MS;
  }

  /**
   * Whether a hovered row can be read now, or why not: dropped (answered since, or no longer
   * readable with a revalidation), or held by the pacers.
   */
  private hoverReadable(state: TargetState, now: number): "read" | "drop" | "hold" {
    const { sessionId, githubHost, url } = state.target;
    if (this.answeredRecently(state, now)) return "drop";
    if (this.hostDisabled(sessionId) || !this.serves(state, REVALIDATE_CAPABILITY, now))
      return "drop";
    if (!this.client.lookup(sessionId, githubHost, url)) return "drop";
    return automaticReadsAllowed(this.cooldownKey(state), this.pacers) ? "read" : "hold";
  }

  /** Send this tab's hovers, at most 25 a call per reader, within the reader's minute. */
  private async sendHovers(): Promise<void> {
    if (this.closed || !this.options.enabled()) return;
    const now = this.now();
    let wake: number | null = null;
    const byReader = new Map<string, TargetState[]>();
    for (const state of [...this.targets.values()]) {
      if (!state.hovered || state.inFlight) continue;
      const readable = this.hoverReadable(state, now);
      if (readable === "drop") state.hovered = false;
      if (readable === "hold") {
        // Held, not dropped: the pacers' change, or the hold's end, sends it.
        const resumeAt = automaticReadsResumeAt(this.cooldownKey(state), this.pacers);
        if (resumeAt !== null) wake = wake === null ? resumeAt : Math.min(wake, resumeAt);
      }
      if (readable !== "read") continue;
      const key = readerKey(state.target);
      byReader.set(key, [...(byReader.get(key) ?? []), state]);
    }
    const retries = await Promise.all(
      [...byReader].map(([key, states]) => this.startHoverCall(key, states)),
    );
    for (const retry of retries)
      if (retry !== null) wake = wake === null ? retry : Math.min(wake, retry);
    if (wake !== null) this.scheduleHovers(Math.max(0, wake - this.now()));
  }

  /**
   * Reserve a slot for one reader's hovered rows and send up to 25 of them. The reader is
   * claimed before the reservation, so it has one call out at a time; the rest go when it
   * answers.
   *
   * @returns When to try again where the reader's minute is spent; else null.
   */
  private async startHoverCall(key: string, states: TargetState[]): Promise<number | null> {
    // The reader's call out, or being reserved, may finish without asking for hovers again.
    if (this.inFlight.has(key)) return roundDue(this.now() + DUE_STEP_MS);
    this.inFlight.add(key);
    const reservedAt = this.now();
    if (!(await this.reserve(key, reservedAt))) {
      this.unclaim(key);
      return roundDue(this.now() + DUE_STEP_MS);
    }
    // The tab may have hidden while the slot was reserved, before its listener ran.
    if (!this.activity.current().visible) for (const state of states) state.hovered = false;
    const now = this.now();
    const batch = states
      .filter(
        (state) => state.hovered && !state.inFlight && this.hoverReadable(state, now) === "read",
      )
      .slice(0, MAX_PULL_REQUESTS_PER_CALL);
    if (this.closed || !this.options.enabled() || batch.length === 0) {
      this.unclaim(key);
      void this.releaseSlot(key, reservedAt);
      return null;
    }
    void this.send(key, "revalidate", batch, { hover: true });
    return null;
  }

  /** Let a reader whose reserved call won't go have another. */
  private unclaim(key: string): void {
    this.inFlight.delete(key);
    this.stepDownIfIdle();
  }

  private drop(state: TargetState): void {
    const idle =
      state.needs.size === 0 &&
      !state.forwarded &&
      !state.prefetch &&
      !state.refresh &&
      !state.inFlight;
    if (idle) this.targets.delete(targetKey(state.target));
  }

  private host(sessionId: string): HostState {
    let host = this.hosts.get(sessionId);
    if (!host) this.hosts.set(sessionId, (host = { strikes: 0, disabled: false }));
    return host;
  }

  /** Run a pass now, after the current task; never more than one at a time. */
  /**
   * Run a pass soon, coalescing what's asked meanwhile: 50 ms for the first, as a page paints,
   * and 250 ms after. `now` runs it after the current task, as a wake or a forwarded key needs:
   * a hidden tab's timers are throttled.
   */
  private schedule(now = false): void {
    if (this.closed) return;
    if (now) {
      queueMicrotask(() => void this.pump());
      return;
    }
    if (this.coalesceTimer) return;
    this.coalesceTimer = setTimeout(
      () => {
        this.coalesceTimer = null;
        void this.pump();
      },
      this.passes === 0 ? FIRST_COALESCE_MS : COALESCE_MS,
    );
  }

  private onActivity(): void {
    const visible = this.activity.current().visible;
    if (this.role === "leader")
      this.post({ type: "leader", namespace: this.namespace, tabId: this.tabId, visible });
    if (this.role === "forwarder" && visible && !this.leaderVisible)
      this.post({ type: "want-leader", namespace: this.namespace, tabId: this.tabId });
    if (this.role === "leader" && visible) this.stepDownAsked = false;
    // Hiding the tab ends the user's rest: a hover held for the reader's minute or a pause goes.
    if (!visible) for (const state of this.targets.values()) state.hovered = false;
    this.schedule();
  }

  private post(message: ChannelMessage): void {
    this.channel?.postMessage(message);
  }

  private async receive(data: unknown): Promise<void> {
    const message = data as ChannelMessage | null;
    if (this.closed || !message || message.namespace !== this.namespace) return;
    if (message.type === "leader") {
      this.leaderVisible = message.visible;
      this.leaderHeardAt = this.now();
      if (this.role === "forwarder") {
        // A new leader, or one that changed: tell it what this tab still needs.
        this.forward();
        if (this.activity.current().visible && !message.visible)
          this.post({ type: "want-leader", namespace: this.namespace, tabId: this.tabId });
      }
    } else if (message.type === "want-leader") {
      if (this.role === "leader" && !this.activity.current().visible) {
        this.stepDownAsked = true;
        this.stepDownIfIdle();
      }
    } else if (message.type === "stepped-down") {
      // A tab that steps down is heard too: until another leads, a hidden tab waits its turn.
      this.leaderHeardAt = this.now();
      if (this.role === "forwarder" && this.activity.current().visible) await this.tryLead();
    } else if (message.type === "keys" && this.role === "leader") {
      for (const key of message.keys) this.acceptForwarded(key);
      // A hidden leader's timers are throttled: forwarded keys go as soon as a slot is free.
      this.schedule(true);
    }
  }

  private acceptForwarded(key: ForwardedKey): void {
    const state = this.state(key);
    state.forwarded = {
      need: key.need,
      expiresAt: this.now() + FORWARDED_TTL_MS,
      served: new Set(Array.isArray(key.served) ? key.served : []),
    };
    if (key.refresh) state.refresh = true;
  }

  private stepDownIfIdle(): void {
    if (!this.stepDownAsked || this.inFlight.size > 0 || this.role !== "leader") return;
    this.stepDownAsked = false;
    this.role = "forwarder";
    this.leaderHeardAt = this.now();
    this.release?.();
    this.release = null;
    this.post({ type: "stepped-down", namespace: this.namespace, tabId: this.tabId });
  }

  /**
   * A shown tab may take the lock whenever it's free. A hidden one only when no leader has been
   * heard for a while, as when the leader's tab closed, so it doesn't win back a lock it just
   * handed to a shown tab.
   */
  private mayLead(): boolean {
    if (this.activity.current().visible || this.leaderHeardAt === null) return true;
    return this.now() - this.leaderHeardAt >= LEADER_SILENCE_MS;
  }

  private async tryLead(): Promise<boolean> {
    const locks = this.options.locks;
    if (!locks || this.role !== "forwarder") return this.role !== "forwarder";
    const release = await locks.tryAcquire(`omnigent-pr-metadata:${this.namespace}`);
    if (!release) return false;
    if (this.closed) {
      release();
      return false;
    }
    this.release = release;
    this.role = "leader";
    this.post({
      type: "leader",
      namespace: this.namespace,
      tabId: this.tabId,
      visible: this.activity.current().visible,
    });
    this.schedule();
    return true;
  }

  /** Send the leader every key this tab has due, with how it's shown here. */
  private forward(): void {
    const now = this.now();
    const keys: ForwardedKey[] = [];
    for (const state of this.targets.values()) {
      const need = this.strongestNeed(state, now, false);
      if (!need && !state.refresh) continue;
      keys.push({
        ...state.target,
        need: need ?? { fields: [], visibility: "visible" },
        refresh: state.refresh,
        // The leader may never have opened this session: say what its host lists here.
        served: [REVALIDATE_CAPABILITY, COLD_FILL_CAPABILITY].filter((capability) =>
          this.options.transport.serves(state.target.sessionId, capability),
        ),
      });
      if (state.refresh) {
        // This tab can't see the leader's answer arrive: the request is handed over.
        state.refresh = false;
        for (const waiter of state.refreshWaiters.splice(0)) waiter();
      }
    }
    if (keys.length)
      this.post({ type: "keys", namespace: this.namespace, tabId: this.tabId, keys });
  }

  /** The most urgent need for a key: this tab's own, or one another tab forwarded. */
  private strongestNeed(state: TargetState, now: number, includeForwarded = true): Need | null {
    const needs = [...state.needs.values()];
    if (state.prefetch) needs.push(state.prefetch);
    if (includeForwarded && state.forwarded) {
      if (state.forwarded.expiresAt > now) needs.push(state.forwarded.need);
      else state.forwarded = undefined;
    }
    const visible = this.activity.current().visible;
    const rank = (need: Need) =>
      need.visibility === "visible" && (visible || need === state.forwarded?.need)
        ? 2
        : need.visibility === "background"
          ? 0
          : 1;
    if (!needs.length) return null;
    const best = Math.max(...needs.map(rank));
    const fields = [...new Set(needs.flatMap((need) => need.fields))];
    return { fields, visibility: best === 2 ? "visible" : best === 1 ? "near" : "background" };
  }

  /** When `state` is next due, how, and how urgently; null when it isn't. */
  private due(
    state: TargetState,
    now: number,
  ): { at: number; mode: Mode; priority: number } | null {
    if (state.inFlight || this.hostDisabled(state.target.sessionId)) return null;
    const need = this.strongestNeed(state, now);
    const entry = this.client.lookup(
      state.target.sessionId,
      state.target.githubHost,
      state.target.url,
    );
    const mode: Mode = entry ? "revalidate" : "cold_fill";
    // The user asked: a refresh reads anyway, as the app's other reads do.
    if (state.refresh) return { at: now, mode, priority: 3 };
    if (!need || need.visibility === "background") return null;
    // Not while the reader's budget is nearly spent, GitHub has it waiting, or the window has
    // been unfocused a while: wake when what holds it ends, or when the pacers change.
    const cooldownKey = this.cooldownKey(state);
    if (!automaticReadsAllowed(cooldownKey, this.pacers)) {
      const resumeAt = automaticReadsResumeAt(cooldownKey, this.pacers);
      return resumeAt === null ? null : { at: Math.max(resumeAt, now + 1), mode, priority: 0 };
    }
    if (!entry) {
      const retryAt = state.coldTriedAt === undefined ? now : state.coldTriedAt + COLD_RETRY_MS;
      return { at: retryAt, mode, priority: need.visibility === "visible" ? 2 : 1 };
    }
    // A cached entry is confirmed only while it's shown; `near` waits for the next look.
    if (need.visibility !== "visible") return null;
    const reviewsAt = this.reviewsDueAt(state, entry, need, now);
    // The leader's own activity paces every key, a follower's too: an idle leader still
    // confirms them hourly, and hands over when a shown follower asks to lead.
    const pendingReads = state.pending.head === entry.data.headSha ? state.pending.reads : 0;
    const interval = confirmationInterval(entry, this.activity.current(), pendingReads);
    // An entry this tab hasn't asked about, as one loaded from IndexedDB, waits its interval
    // from its newest read: a warm load paints with no host call. That read is on the host's
    // clock, so it's capped at when this tab started tracking the key: a host clock ahead of
    // this browser's never delays it past one interval.
    const last = state.askedAt ?? Math.min(newestReadStamp(entry), state.trackedAt);
    const at = interval === null ? null : last === 0 ? now : roundDue(last + interval);
    if (reviewsAt !== null && (at === null || reviewsAt <= at))
      return { at: reviewsAt, mode: "cold_fill", priority: 2 };
    return at === null ? null : { at, mode, priority: 2 };
  }

  /**
   * When an open pull request shown with its reviews has them read, with a cold fill: once
   * none are known, when a revalidation saw it updated or its requested reviewers change, and
   * at least hourly from this tab's last read of them (or since it began showing them). Null
   * where the host serves no cold fill.
   */
  private reviewsDueAt(
    state: TargetState,
    entry: CatalogEntry,
    need: Need,
    now: number,
  ): number | null {
    if (entry.data.state !== "OPEN") return null;
    if (!need.fields.some((field) => field === "reviews" || field === "reviewers")) return null;
    if (!this.serves(state, COLD_FILL_CAPABILITY, now)) return null;
    const at =
      !state.reviewsDue && entry.setAt.reviews !== undefined
        ? roundDue((state.reviewsReadAt ?? state.trackedAt) + BACKSTOP_MS)
        : now;
    // A re-read that failed, was deferred or found nothing waits as any cold fill does.
    return Math.max(at, state.reviewsRetryAt ?? at);
  }

  /** Whether the session's host lists `capability`, here or in the tab that forwarded the key. */
  private serves(state: TargetState, capability: string, now: number): boolean {
    if (this.options.transport.serves(state.target.sessionId, capability)) return true;
    const forwarded = state.forwarded;
    return forwarded !== undefined && forwarded.expiresAt > now && forwarded.served.has(capability);
  }

  /** The cooldown of the login that reads this key's repository, once one has answered. */
  private cooldownKey(state: TargetState): string | null {
    if (!state.repository) return null;
    const reader = this.client.effectiveReader(
      state.target.sessionId,
      state.target.githubHost,
      state.repository,
    );
    return reader ? githubCooldownKey(state.target.githubHost, reader.login) : null;
  }

  private async pump(): Promise<void> {
    if (this.pumping) {
      this.pumpAgain = true;
      return;
    }
    this.pumping = true;
    try {
      await this.passUntilSettled();
    } finally {
      this.pumping = false;
    }
  }

  /** One pass, then another while something asked for one during it. */
  private async passUntilSettled(): Promise<void> {
    this.pumpAgain = false;
    await this.pass();
    if (this.pumpAgain && !this.closed) await this.passUntilSettled();
  }

  private async pass(): Promise<void> {
    if (this.closed || !this.options.enabled()) return;
    this.passes += 1;
    if (this.role === "forwarder" && !(this.mayLead() && (await this.tryLead()))) {
      this.forward();
      this.wakeAt(this.nextDue(this.now()));
      return;
    }
    const now = this.now();
    const byReader = new Map<string, { state: TargetState; mode: Mode; priority: number }[]>();
    let wake: number | null = null;
    for (const state of this.targets.values()) {
      const due = this.due(state, now);
      if (!due) continue;
      if (due.at > now) {
        wake = wake === null ? due.at : Math.min(wake, due.at);
        continue;
      }
      const capability = due.mode === "revalidate" ? REVALIDATE_CAPABILITY : COLD_FILL_CAPABILITY;
      // A host that doesn't list the mode gets nothing; its surfaces read as before.
      if (!this.serves(state, capability, now)) continue;
      const key = readerKey(state.target);
      const list = byReader.get(key) ?? [];
      list.push({ state, mode: due.mode, priority: due.priority });
      byReader.set(key, list);
    }
    // Each reader's call is reserved and sent on its own: one reader's full window never
    // holds back another's.
    const retries = await Promise.all(
      [...byReader].map(([key, list]) => this.startCall(key, list)),
    );
    for (const retry of retries)
      if (retry !== null) wake = wake === null ? retry : Math.min(wake, retry);
    this.wakeAt(wake);
  }

  /**
   * Reserve a slot for one reader's most urgent keys and send them in one call.
   *
   * @returns When to try again if the reader's window is full, else null.
   */
  private async startCall(
    key: string,
    list: { state: TargetState; mode: Mode; priority: number }[],
  ): Promise<number | null> {
    // A hover's reservation may be refused without passing again: look again soon.
    if (this.inFlight.has(key)) return roundDue(this.now() + DUE_STEP_MS);
    list.sort((left, right) => right.priority - left.priority);
    const mode = list[0].mode;
    const batch = list
      .filter((item) => item.mode === mode)
      .slice(0, MAX_PULL_REQUESTS_PER_CALL)
      .map((item) => item.state);
    // Claimed before the reservation: a hover's call can't start for this reader meanwhile.
    this.inFlight.add(key);
    if (!(await this.reserve(key))) {
      this.unclaim(key);
      // The minute's calls are spent: try again when the window can have room.
      return roundDue(this.now() + DUE_STEP_MS);
    }
    if (this.closed || !this.options.enabled()) {
      this.unclaim(key);
      return null;
    }
    void this.send(key, mode, batch);
    return null;
  }

  private nextDue(now: number): number | null {
    let wake: number | null = null;
    for (const state of this.targets.values()) {
      const due = this.due(state, now);
      if (due && due.at > now) wake = wake === null ? due.at : Math.min(wake, due.at);
    }
    return wake;
  }

  private wakeAt(time: number | null): void {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (time === null || this.closed) return;
    this.timer = setTimeout(() => this.schedule(true), Math.max(0, time - this.now()));
  }

  /**
   * `hover`: a hover's read sends `readCi: false`, so it asks for no CI itself. The host may
   * still read CI with GraphQL where the pull's head or base changed; the schedule reads it
   * otherwise, when due.
   */
  private validators(
    state: TargetState,
    entry: CatalogEntry,
    now: number,
    hover = false,
  ): {
    init: ValidatorsInit;
    sent: SentValidators;
  } {
    const { pull } = entry.validators;
    const readCi = !hover && readsCi(entry, { askedAt: state.ciAskedAt, owed: state.ciOwed }, now);
    return {
      init: {
        pull: pull?.etag ?? "",
        // The host reads CI on its own when the pull's head or base differs from these.
        headSha: entry.data.headSha ?? "",
        baseRef: entry.data.baseRef ?? "",
        readCi,
      },
      sent: { pull, readCi },
    };
  }

  private async send(
    key: string,
    mode: Mode,
    batch: TargetState[],
    { hover = false }: { hover?: boolean } = {},
  ): Promise<void> {
    const now = this.now();
    const { sessionId, githubHost } = batch[0].target;
    const sent = new Map<string, SentValidators>();
    const call: ListStatsCall = {
      prUrls: [],
      revalidate: mode === "revalidate",
      validators: {},
      fields: [],
    };
    const fields = new Set<PullRequestListField>();
    for (const state of batch) {
      state.inFlight = true;
      // Any read of it answers a hover, whichever mode, and whoever sent it.
      state.hovered = false;
      call.prUrls.push(state.target.url);
      const need = this.strongestNeed(state, now);
      if (mode === "revalidate") {
        const entry = this.client.lookup(sessionId, githubHost, state.target.url);
        // A hover never moves the schedule's clock: pin it where it stood before the hover.
        if (entry && hover) state.askedAt ??= Math.min(newestReadStamp(entry), state.trackedAt);
        if (entry) {
          const { init, sent: validators } = this.validators(state, entry, now, hover);
          call.validators[state.target.url] = init;
          sent.set(state.target.url, validators);
          if (init.readCi) {
            state.ciAskedAt = now;
            // Owed until an answer records CI: a thrown call or a missing row leaves it owed.
            state.ciOwed = true;
          }
        }
      } else {
        for (const field of need?.fields ?? []) {
          const requested = FIELD_REQUESTS[field];
          if (requested !== undefined) fields.add(requested);
        }
      }
    }
    call.fields = [...fields].sort((left, right) => left - right);
    for (const state of batch) {
      // What was asked, after any change in what the key needs while its slot was reserved.
      state.reviewsAsked =
        mode === "cold_fill" && call.fields.includes(PullRequestListField.REVIEWERS);
      // Reviews asked for aren't asked again before then, unless the answer records them.
      if (state.reviewsAsked) state.reviewsRetryAt = now + COLD_RETRY_MS;
    }
    this.inFlight.add(key);
    let answer: unknown = null;
    let failed = false;
    // When the call went, on this tab's clock: a host the session moved away from since
    // answers it late, and that answer is refused.
    const sentAt = this.now();
    try {
      answer = await this.options.transport.listStats(sessionId, call);
    } catch {
      failed = true;
    }
    this.inFlight.delete(key);
    if (!this.closed && !failed)
      this.recordAnswer(mode, sessionId, githubHost, answer, batch, sent, sentAt, hover);
    for (const state of batch) {
      state.inFlight = false;
      // A failed hover paces nothing: neither the schedule nor the next hover.
      if (failed && !hover) state.askedAt = this.now();
      if (failed && mode === "cold_fill") state.coldTriedAt = this.now();
      if (state.refresh) {
        state.refresh = false;
        for (const waiter of state.refreshWaiters.splice(0)) waiter();
      }
      if (state.prefetch && !failed) state.prefetch = undefined;
      this.drop(state);
    }
    this.stepDownIfIdle();
    // The reader's next batch goes as soon as this one answered, and any hover it held back.
    this.schedule(true);
    this.scheduleHoversIfQueued();
  }

  private recordAnswer(
    mode: Mode,
    sessionId: string,
    githubHost: string,
    answer: unknown,
    batch: TargetState[],
    sent: Map<string, SentValidators>,
    sentAt: number,
    hover = false,
  ): void {
    const stamp = answerStamp(answer);
    const rows = answerRows(answer, mode);
    if (!stamp || !rows) {
      // An answer no metadata host would send: the host rolled back, so read as before.
      this.disableHost(sessionId);
      return;
    }
    this.noteClock(sessionId, stamp);
    const byUrl = new Map(rows.map((row) => [String(row.url ?? "").toLowerCase(), row]));
    const outcomes: RowOutcome[] = [];
    for (const state of batch) {
      const row = byUrl.get(state.target.url.toLowerCase());
      if (!row) continue;
      const refresh = state.refresh;
      let outcome: RowOutcome;
      if (mode === "cold_fill") {
        outcome = recordColdFillRow(
          this.client,
          sessionId,
          githubHost,
          stamp,
          row,
          refresh,
          sentAt,
        );
      } else {
        const before = this.client.lookup(sessionId, githubHost, state.target.url)?.data;
        const recorded = recordRevalidateRow(
          this.client,
          sessionId,
          githubHost,
          stamp,
          row,
          sent.get(state.target.url) ?? {},
          refresh,
          sentAt,
        );
        outcome = recorded.outcome;
        // A deferred or failed CI read never stands for unchanged: the next one asks again.
        // A hover asks no CI; where the host read it anyway (a new head or base), that read is
        // the schedule's confirmation, so one due next doesn't read the same CI again.
        const ciAnswered = outcome === "recorded" && (!hover || recorded.ciAnswered);
        if (ciAnswered) state.ciOwed = recorded.ciOwed;
        if (hover && ciAnswered) state.ciAskedAt = this.now();
        if (hover && ciAnswered && !recorded.ciOwed) state.askedAt = this.now();
        const after = this.client.lookup(sessionId, githubHost, state.target.url)?.data;
        if (
          after?.updatedAt !== before?.updatedAt ||
          reviewerSet(after?.requestedReviewers) !== reviewerSet(before?.requestedReviewers)
        )
          state.reviewsDue = true;
        const observedCi =
          outcome === "recorded" &&
          (sent.get(state.target.url)?.readCi === true || recorded.ciAnswered) &&
          !recorded.ciOwed;
        state.pending = pendingAfter(state.pending, before, after, observedCi);
      }
      outcomes.push(outcome);
      // Owed reviews are settled only by an answer that read them.
      if (mode === "cold_fill" && outcome === "recorded" && state.reviewsAsked) {
        state.reviewsReadAt = this.now();
        state.reviewsDue = false;
        state.reviewsRetryAt = undefined;
      }
      // What a hover's cooldown counts from: an answer recorded, never a failed attempt.
      if (outcome === "recorded" || outcome === "missing") state.recordedAt = this.now();
      if (outcome === "deferred") continue;
      // A hover's answer moves the schedule only where the host read CI for it (set above).
      if (!hover) state.askedAt = this.now();
      if (mode === "cold_fill") state.coldTriedAt = this.now();
    }
    this.notePacing(githubHost, mode, answer, rows);
    const host = this.host(sessionId);
    if (outcomes.some((outcome) => outcome === "recorded" || outcome === "missing"))
      host.strikes = 0;
    else if (outcomes.length && outcomes.every((outcome) => outcome === "unresolved")) {
      host.strikes += 1;
      if (host.strikes >= UNRESOLVED_STRIKES) this.disableHost(sessionId);
    }
  }

  /**
   * Tell the app's pacers what GitHub said: a rate-limited row puts its login in a cooldown,
   * until GitHub's reset where the answer gives one; an answered one ends it. The budget an
   * answer reports is kept for its login, where every row was read as that one login.
   */
  private notePacing(
    githubHost: string,
    mode: Mode,
    answer: unknown,
    rows: Record<string, unknown>[],
  ): void {
    const body = answer as { rate_limit?: unknown; rate_limited?: unknown };
    const resource = mode === "revalidate" ? "core" : "graphql";
    const budgets = rateLimitBudgets(body.rate_limit);
    const logins = new Set(
      rows.flatMap((row) => (typeof row.login === "string" ? [row.login.toLowerCase()] : [])),
    );
    const limited = new Set<string>();
    const answered = new Set<string>();
    for (const row of rows) {
      const login = typeof row.login === "string" ? row.login.toLowerCase() : null;
      if (!login) continue;
      if (rowRateLimited(row, body.rate_limited === true, logins.size === 1)) limited.add(login);
      else if (row.status === "found" || row.status === "missing") answered.add(login);
    }
    // A login limited anywhere in the answer stays in its cooldown, whatever else answered.
    for (const login of limited) {
      const budget = budgets.find((item) => item.resource === resource);
      const retryAt = budget && budget.remaining === 0 ? budget.resetAt : null;
      this.pacers.cooldowns.rateLimited(githubCooldownKey(githubHost, login), retryAt, {
        kind: "primary",
        resource,
        ...(retryAt === null ? {} : { resetAt: retryAt }),
      });
    }
    for (const login of answered)
      if (!limited.has(login)) this.pacers.cooldowns.answered(githubCooldownKey(githubHost, login));
    if (logins.size !== 1) return;
    const key = githubCooldownKey(githubHost, [...logins][0]);
    for (const budget of budgets) this.pacers.budgets.observe(key, budget);
  }

  /**
   * A new boot of the host whose stamps are older than the newest seen means its clock
   * stepped back: its entries lose their stamps, so its next answers replace them.
   */
  private noteClock(sessionId: string, stamp: AnswerStamp): void {
    const host = this.host(sessionId);
    const previous = host.clock;
    if (
      previous &&
      previous.hostId === stamp.hostId &&
      previous.bootId !== stamp.bootId &&
      stamp.readAt < previous.maxReadAt
    ) {
      this.client.clearStamps(sessionId, stamp.hostId);
      host.clock = { bootId: stamp.bootId, hostId: stamp.hostId, maxReadAt: stamp.readAt };
      return;
    }
    host.clock = {
      bootId: stamp.bootId,
      hostId: stamp.hostId,
      maxReadAt: Math.max(stamp.readAt, previous?.hostId === stamp.hostId ? previous.maxReadAt : 0),
    };
  }

  /** A marked answer came back unstamped: its host rolled back, so the session reads as before. */
  hostRolledBack(sessionId: string): void {
    this.disableHost(sessionId);
  }

  private disableHost(sessionId: string): void {
    const host = this.host(sessionId);
    if (host.disabled) return;
    host.disabled = true;
    this.client.forget({ sessionId });
    for (const listener of this.hostListeners) listener();
  }
}
