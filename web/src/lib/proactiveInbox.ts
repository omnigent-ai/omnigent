// Agent-posted Inbox suggestions (`/v1/inbox/items`): wire types, the API
// calls, and pure helpers the Inbox page renders from. Kept free of React so
// the mapping, cache updates, and link checks are unit-testable.
import { authenticatedFetch } from "@/lib/identity";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

export type SuggestionKind = "followup" | "info" | "reminder";
export type SuggestionStatus = "unread" | "read" | "snoozed" | "done" | "dismissed";
type UserResolution =
  "none" | "action_taken" | "already_done" | "useful" | "not_relevant" | "incorrect" | "not_now";
export type SuggestionResolution = UserResolution | "withdrawn" | "answered";

export interface SuggestionLink {
  type: "session" | "pr" | "url";
  ref: string;
  label?: string;
}

/**
 * An agent-defined button carrying `prompt`. It opens a new session prefilled
 * with the prompt, or, with `target: "source_session"`, sends the prompt as the
 * viewer's message to the session that posted the item.
 */
export interface SuggestionAction {
  label: string;
  prompt: string;
  /** Present only for "source_session"; absent, or any other value, means a new session. */
  target?: "source_session";
}

/** One suggestion an agent posted to the viewer's Inbox. Times are epoch seconds. */
/**
 * One rich-content block on a suggestion, such as `{type: "chart", chart: {...}}`.
 * Its content is unvalidated; the block's renderer checks it and skips what it
 * cannot draw.
 */
export interface SuggestionMediaBlock {
  type: string;
  [field: string]: unknown;
}

export interface Suggestion {
  id: string;
  kind: SuggestionKind;
  title: string;
  bodyMd: string;
  links: SuggestionLink[];
  actions: SuggestionAction[];
  /** Rich content drawn on the card, in order. */
  media: SuggestionMediaBlock[];
  sourceSessionId: string;
  /** Agent of the posting session; Omni Advisor's items carry its agent id. */
  agentId: string;
  status: SuggestionStatus;
  resolution: SuggestionResolution;
  resolutionAction?: number | null;
  feedbackText?: string | null;
  resolvedAt?: number | null;
  /** When it was posted, or when a snooze brings it back. */
  createdAt: number;
}

interface SuggestionWire {
  id: string;
  kind: SuggestionKind;
  title: string;
  body_md: string;
  links?: SuggestionLink[];
  actions?: (Omit<SuggestionAction, "target"> & { target?: unknown })[];
  media?: unknown;
  source_session_id: string;
  agent_id?: string;
  status: SuggestionStatus;
  resolution?: SuggestionResolution;
  resolution_action?: number | null;
  feedback_text?: string | null;
  resolved_at?: number | null;
  created_at: number;
}

export interface SuggestionPage {
  data: Suggestion[];
  nextCursor: string | null;
  unreadCount: number;
  /** The server stops counting at its limit; show the count as "N+". */
  unreadCountCapped: boolean;
}

/** States still waiting on the viewer; done and dismissed items leave the Inbox. */
export const OPEN_SUGGESTION_STATUSES: readonly SuggestionStatus[] = ["unread", "read"];

/** What the UI calls the proactive agent; the one place to change when it is renamed. */
export const PROACTIVE_AGENT_DISPLAY_NAME = "Omni Advisor";
/** What Omni Advisor's switch says it does, for the viewer's own switch and the workspace's. */
export const PROACTIVE_AGENT_SCOPE_COPY = {
  me: `${PROACTIVE_AGENT_DISPLAY_NAME} reads your recent sessions on a schedule and posts follow-ups, related information, and reminders to your Inbox.`,
  workspace: `Let ${PROACTIVE_AGENT_DISPLAY_NAME} post follow-ups, related information, and reminders to each user's Inbox. Users can turn it off for themselves.`,
} as const;
export const SUGGESTION_PAGE_SIZE = 50;
/** React Query root shared by every suggestion-list variant for one viewer. */
export const PROACTIVE_INBOX_QUERY_ROOT = "proactive-inbox";

/** Reasons the Dismiss menu offers, in menu order. */
export const DISMISS_REASONS: readonly {
  resolution: Exclude<UserResolution, "none" | "action_taken">;
  label: string;
}[] = [
  { resolution: "already_done", label: "Already done" },
  { resolution: "useful", label: "Useful, no action needed" },
  { resolution: "not_relevant", label: "Not relevant" },
  { resolution: "incorrect", label: "Incorrect" },
  { resolution: "not_now", label: "Not now" },
];

/** Why an item left the open list, and whether the viewer can put it back there. */
export function suggestionOutcome(item: Suggestion): { label: string; reopenable: boolean } {
  if (item.status === "snoozed") {
    return { label: snoozedUntilText(item.createdAt), reopenable: true };
  }
  const reason = DISMISS_REASONS.find(({ resolution }) => resolution === item.resolution);
  if (reason) {
    const label = reason.resolution === "not_now" ? "Dismissed" : reason.label;
    return { label, reopenable: true };
  }
  const chosen = item.actions[item.resolutionAction ?? -1]?.label;
  const labels: Partial<Record<SuggestionResolution, string>> = {
    action_taken: chosen ? `You chose “${chosen}”` : "Action taken",
    answered: "Answered",
    withdrawn: "Withdrawn by the session",
  };
  return { label: labels[item.resolution] ?? "Closed", reopenable: false };
}

/** What the plain Dismiss click records: the least committal dismissal. */
export const DISMISS_WITHOUT_REASON: SuggestionUpdate = { resolution: "not_now" };

export const snoozedUntilText = (until: number) => `Hidden until ${formatMessageTimestamp(until)}`;

/** When the Later menu offers to bring an item back, in epoch seconds, soonest first. */
export function snoozeChoices(now: Date = new Date()): { label: string; until: number }[] {
  const inAnHour = new Date(now.getTime() + 60 * 60_000);
  const morningIn = (days: number) =>
    new Date(now.getFullYear(), now.getMonth(), now.getDate() + days, 9);
  const daysToMonday = 8 - (now.getDay() || 7);
  return [
    { label: "In 1 hour", at: inAnHour },
    { label: "Tomorrow", at: morningIn(1) },
    // On a Sunday, tomorrow is Monday.
    ...(daysToMonday > 1 ? [{ label: "Monday", at: morningIn(daysToMonday) }] : []),
  ].map(({ label, at }) => ({ label, until: Math.floor(at.getTime() / 1000) }));
}

export function suggestionFromWire(wire: SuggestionWire): Suggestion {
  return {
    id: wire.id,
    kind: wire.kind,
    title: wire.title,
    bodyMd: wire.body_md,
    links: wire.links ?? [],
    actions: (wire.actions ?? []).flatMap((action) =>
      typeof action?.label === "string" && typeof action?.prompt === "string"
        ? [
            {
              label: action.label,
              prompt: action.prompt,
              // A value this client doesn't know falls back to a new session.
              ...(action.target === "source_session" ? { target: "source_session" as const } : {}),
            },
          ]
        : [],
    ),
    media: Array.isArray(wire.media)
      ? wire.media.filter(
          (block): block is SuggestionMediaBlock =>
            typeof block === "object" && block !== null && typeof block.type === "string",
        )
      : [],
    sourceSessionId: wire.source_session_id,
    agentId: wire.agent_id ?? "",
    status: wire.status,
    resolution: wire.resolution ?? "none",
    resolutionAction: wire.resolution_action,
    feedbackText: wire.feedback_text,
    resolvedAt: wire.resolved_at,
    createdAt: wire.created_at,
  };
}

/** One page of the viewer's suggestions in `statuses`, newest first. */
export async function listSuggestions(
  after: string | null,
  statuses: readonly SuggestionStatus[] = OPEN_SUGGESTION_STATUSES,
  signal?: AbortSignal,
): Promise<SuggestionPage> {
  const params = new URLSearchParams({ limit: String(SUGGESTION_PAGE_SIZE) });
  for (const status of statuses) params.append("status", status);
  if (after !== null) params.set("after", after);
  const res = await authenticatedFetch(`/v1/inbox/items?${params}`, { signal });
  if (!res.ok) throw await apiErrorFromResponse(res);
  const page = (await res.json()) as {
    data: SuggestionWire[];
    next_cursor: string | null;
    unread_count: number;
    unread_count_capped?: boolean;
  };
  return {
    data: page.data.map(suggestionFromWire),
    nextCursor: page.next_cursor,
    unreadCount: page.unread_count,
    unreadCountCapped: page.unread_count_capped === true,
  };
}

/**
 * A PATCH body: mark read or unread, hide until a time (`null` brings the item
 * back now), or close the item with a resolution.
 */
export type SuggestionUpdate =
  | { status: "read" | "unread" }
  | { snoozedUntil: number | null }
  | { resolution: "action_taken"; resolutionAction: number }
  | { resolution: Exclude<UserResolution, "action_taken"> };

/** The server's reply to an update: the item, and the viewer's unread total after it. */
export interface SuggestionUpdateResult {
  item: Suggestion;
  unreadCount: number;
  unreadCountCapped: boolean;
}

/** Record the viewer's response to one suggestion. */
export async function updateSuggestion(
  id: string,
  update: SuggestionUpdate,
): Promise<SuggestionUpdateResult> {
  const body =
    "status" in update
      ? { status: update.status }
      : "snoozedUntil" in update
        ? { snoozed_until: update.snoozedUntil ?? 0 }
        : update.resolution === "action_taken"
          ? { resolution: update.resolution, resolution_action: update.resolutionAction }
          : { resolution: update.resolution };
  const res = await authenticatedFetch(`/v1/inbox/items/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  const reply = (await res.json()) as SuggestionWire & {
    unread_count: number;
    unread_count_capped?: boolean;
  };
  return {
    item: suggestionFromWire(reply),
    unreadCount: reply.unread_count,
    unreadCountCapped: reply.unread_count_capped === true,
  };
}

/** The server's reply to one mark-read (or batch dismiss) call. */
export interface MarkReadBatchResult {
  /** The open suggestions this call changed. */
  markedIds: string[];
  /** Pass to the next call; `null` once no item is left past this batch. */
  nextCursor: string | null;
  /**
   * On a walk that starts at the newest (no `after`), the newest scanned
   * row's key: the caller bounds its newer-items walk with it. `null`
   * otherwise.
   */
  firstCursor: string | null;
  unreadCount: number;
  unreadCountCapped: boolean;
}

/**
 * Mark one bounded batch of the viewer's unread suggestions read — or, with
 * *dismiss*, close its open (unread or read) suggestions with the ``not_now``
 * resolution, atomically open-only — for *agentId* only when set, starting
 * after *after*. The write re-checks each item's status, so an item resolved
 * concurrently keeps its resolution. Needs `inbox_mark_all_read` in the server
 * info; *dismiss* needs `inbox_dismiss_all`.
 */
export async function markAllSuggestionsRead(
  agentId: string | null,
  after: string | null = null,
  dismiss = false,
  newerThan: string | null = null,
): Promise<MarkReadBatchResult> {
  const body: Record<string, unknown> = {};
  if (agentId !== null) body.agent_id = agentId;
  if (after !== null) body.after = after;
  if (dismiss) {
    body.dismiss = true;
    if (newerThan !== null) body.newer_than = newerThan;
  }
  const res = await authenticatedFetch("/v1/inbox/items/mark-read", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  const reply = (await res.json()) as {
    marked_ids: string[];
    next_cursor: string | null;
    first_cursor?: string | null;
    unread_count: number;
    unread_count_capped?: boolean;
  };
  return {
    markedIds: reply.marked_ids,
    nextCursor: reply.next_cursor,
    firstCursor: reply.first_cursor ?? null,
    unreadCount: reply.unread_count,
    unreadCountCapped: reply.unread_count_capped === true,
  };
}

/**
 * Write a mark-read or dismiss batch into cached pages: with *dismiss*, the
 * changed items leave the open lists; otherwise the unread ones turn read.
 * Every page's total is set to the server's count after the batch.
 */
export function reconcileMarkAllRead(
  pages: SuggestionPage[],
  saved: MarkReadBatchResult,
  dismiss = false,
): SuggestionPage[] {
  const marked = new Set(saved.markedIds);
  return pages.map((page) => ({
    ...page,
    unreadCount: saved.unreadCount,
    unreadCountCapped: saved.unreadCountCapped,
    data: page.data.flatMap((item) => {
      if (!marked.has(item.id)) return [item];
      if (dismiss) return [];
      return item.status === "unread" ? [{ ...item, status: "read" }] : [item];
    }),
  }));
}

/** The status an update moves an item to, matching the server's rules. */
export function statusAfterUpdate(update: SuggestionUpdate): SuggestionStatus {
  if ("status" in update) return update.status;
  if ("snoozedUntil" in update) return update.snoozedUntil === null ? "read" : "snoozed";
  if (update.resolution === "none") return "read";
  return update.resolution === "action_taken" || update.resolution === "already_done"
    ? "done"
    : "dismissed";
}

/** How the unread total moves when one item goes from one status to another. */
export function unreadDelta(from: SuggestionStatus | undefined, to: SuggestionStatus): number {
  if (from === undefined) return 0;
  return Number(to === "unread") - Number(from === "unread");
}

/** Move every page's unread total; a capped total stays as the server sent it. */
export function adjustUnreadCount(pages: SuggestionPage[], delta: number): SuggestionPage[] {
  if (delta === 0) return pages;
  return pages.map((page) =>
    page.unreadCountCapped ? page : { ...page, unreadCount: Math.max(0, page.unreadCount + delta) },
  );
}

/**
 * Apply an update to cached pages, adjusting the unread count to match.
 *
 * Pages that hold the item say how its status changes. Pages that do not,
 * such as another tab's list whose loaded pages stop before the item, move
 * their total from `from`, the status the item had before this update.
 */
export function applySuggestionUpdate(
  pages: SuggestionPage[],
  id: string,
  update: SuggestionUpdate,
  from?: SuggestionStatus,
): SuggestionPage[] {
  const nextStatus = statusAfterUpdate(update);
  let delta = 0;
  let seen = false;
  const updated = pages.map((page) => ({
    ...page,
    data: page.data.flatMap((item) => {
      if (item.id !== id) return [item];
      seen = true;
      delta += unreadDelta(item.status, nextStatus);
      return OPEN_SUGGESTION_STATUSES.includes(nextStatus) ? [{ ...item, status: nextStatus }] : [];
    }),
  }));
  // Every page carries the same total.
  return adjustUnreadCount(updated, seen ? delta : unreadDelta(from, nextStatus));
}

/**
 * Write the server's reply to an update into cached pages: replace an open
 * item, drop a resolved one, and set every page's unread total to the count
 * the server reported after the change. An item the cache does not hold is
 * left for the next fetch to place; the total still comes from the server.
 */
export function reconcileSuggestion(
  pages: SuggestionPage[],
  saved: SuggestionUpdateResult,
): SuggestionPage[] {
  const isOpen = OPEN_SUGGESTION_STATUSES.includes(saved.item.status);
  return pages.map((page) => ({
    ...page,
    unreadCount: saved.unreadCount,
    unreadCountCapped: saved.unreadCountCapped,
    data: page.data.flatMap((item) =>
      item.id !== saved.item.id ? [item] : isOpen ? [saved.item] : [],
    ),
  }));
}

/** Where a suggestion sits in cached pages. */
export interface SuggestionPlace {
  page: number;
  index: number;
  item: Suggestion;
}

export function locateSuggestion(pages: SuggestionPage[], id: string): SuggestionPlace | null {
  for (const [page, { data }] of pages.entries()) {
    const index = data.findIndex((item) => item.id === id);
    if (index !== -1) return { page, index, item: data[index] };
  }
  return null;
}

/** The badge text for an unread count, e.g. `"100+"` once the server stops counting. */
export function unreadCountText(count: number, capped: boolean): string {
  return capped ? `${count}+` : String(count);
}

/** Where a link goes: a session in this app, an external http(s) page, or nowhere. */
export type SuggestionLinkTarget =
  { kind: "session"; path: string } | { kind: "external"; href: string } | null;

/**
 * The URL for an agent-written reference when it is a plain web link: an
 * explicit http(s) scheme, a host, and no user name or password (the server
 * applies the same rule). `null` for anything else.
 */
export function safeWebHref(ref: string): string | null {
  const trimmed = ref.trim();
  if (!/^https?:\/\//i.test(trimmed)) return null;
  try {
    const url = new URL(trimmed);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    if (!url.hostname || url.username || url.password) return null;
    return url.toString();
  } catch {
    return null;
  }
}

export function suggestionLinkTarget(link: SuggestionLink): SuggestionLinkTarget {
  const ref = link.ref.trim();
  if (!ref) return null;
  if (link.type === "session") return { kind: "session", path: `/c/${encodeURIComponent(ref)}` };
  // Agents write these refs, so only plain web links are rendered as links.
  const href = safeWebHref(ref);
  return href ? { kind: "external", href } : null;
}

export function suggestionKindLabel(kind: SuggestionKind): string {
  if (kind === "followup") return "Suggested follow-up";
  if (kind === "reminder") return "Reminder";
  return "For your information";
}

/** The first line of a markdown body, stripped of leading markdown markers. */
export function suggestionPreview(bodyMd: string, maxChars = 200): string {
  const line = bodyMd
    .split("\n")
    // Only strip a leading markdown marker when it's a real prefix (followed by
    // whitespace or end of line), so content like "-5°C" / "3.5 h" stays intact.
    .map((part) => part.replace(/^\s*(?:[#>*-]+|\d+\.)(?=\s|$)\s*/, "").trim())
    .find(Boolean);
  if (!line) return "";
  return line.length > maxChars ? `${line.slice(0, maxChars - 1)}…` : line;
}
