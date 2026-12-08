// Otto, the person's assistant: its status, its Needs-you list and its chat.
//
// Every read and write goes through the functions below, against the server's
// `/v1/assistant` routes and Otto's own session. The `*FromWire` mappers turn the
// server's shapes into the page's.
import type { ConversationItem } from "@/lib/conversationItems";
import * as factoryApi from "@/lib/factoryApi";
import { authenticatedFetch } from "@/lib/identity";
import { uploadFile } from "@/lib/filesApi";
import * as boardApi from "@/lib/projectTicketsApi";
import {
  apiErrorFromResponse,
  approve,
  fetchSessionItemsPage,
  getSessionSlim,
  postEvent,
} from "@/lib/sessionsApi";
import {
  type OttoNotificationPrefs,
  type OttoNotificationPrefsPatch,
  type OttoNotificationPrefsWire,
  notificationPrefsFromWire,
  notificationPrefsPatchToWire,
} from "./ottoNotifications";
import type { OttoPersonAction } from "./ottoChat";
import { type OttoPrompt, ottoPromptsFromPending } from "./ottoPrompts";

/** Whether Otto's session can take a turn right now; `not_started` until Otto is first opened. */
export type OttoState = "ready" | "starting" | "working" | "offline" | "not_started";

export interface OttoStatus {
  sessionId: string | null;
  state: OttoState;
  /** Why Otto can't run, in plain words, while `state` is `offline`. */
  offlineReason: string | null;
  needsYouCount: number;
  /** Otto has told the person something they haven't read yet. */
  unread: boolean;
  /** Id of Otto's newest unread message, so a second one is told apart from the first. */
  unreadItemId: string | null;
  /** First line of that unread message, for a notification's body. */
  unreadPreview: string | null;
  /** Otto hasn't talked with the person yet, so the page greets them. */
  firstRun: boolean;
}

export type NeedsYouKind =
  "decision" | "approval" | "blocked" | "reminder" | "flagged" | "unreachable";

export interface NeedsYouItem {
  id: string;
  kind: NeedsYouKind;
  /** Starts with what the person has to do, such as "Choose a branch base". */
  title: string;
  /** Where the item lives, such as "web-app · T-14". */
  where: string | null;
  waitingSinceMs: number;
  /** One line on why it matters. */
  why: string | null;
  /** In-app path straight to the item, or null when there's nothing to open. */
  href: string | null;
  /** What the item is about, for telling it apart from the same ask shown elsewhere. */
  refs: { ticketId: string | null; sessionId: string | null; elicitationId: string | null };
}

/** `GET /v1/assistant`. */
export interface OttoStatusWire {
  session_id: string | null;
  state: OttoState;
  offline_reason?: string | null;
  needs_you_count: number;
  unread: boolean;
  unread_item_id?: string | null;
  unread_preview?: string | null;
  first_run: boolean;
}

/** One row of `GET /v1/assistant/needs-you`. */
export interface NeedsYouItemWire {
  id: string;
  kind: NeedsYouKind;
  title: string;
  where?: string | null;
  /** Unix epoch seconds. */
  waiting_since: number;
  why?: string | null;
  href?: string | null;
  /** Extra context the page doesn't use yet. */
  project?: { id: string; name: string; board: "factory" | "board" } | null;
  refs?: { ticket_id?: string; session_id?: string; elicitation_id?: string };
}

/** `GET /v1/assistant/needs-you`: already in priority order, and capped. */
export interface NeedsYouListWire {
  items: NeedsYouItemWire[];
  has_more: boolean;
  /** Dismissed items that still ask the same thing; missing from older servers. */
  dismissed?: NeedsYouItemWire[];
}

export interface NeedsYouList {
  items: NeedsYouItem[];
  /** The server has more than it sent; they appear as these are cleared. */
  hasMore: boolean;
  /** What the person dismissed that's still open, so they can bring it back. */
  dismissed: NeedsYouItem[];
}

const OTTO_STATES: readonly OttoState[] = [
  "ready",
  "starting",
  "working",
  "offline",
  "not_started",
];
const NEEDS_YOU_KINDS: readonly NeedsYouKind[] = [
  "decision",
  "approval",
  "blocked",
  "reminder",
  "flagged",
  "unreachable",
];

/** A path inside this app, by the server's rule: no `//host`, no backslash, no control
 * characters. Browsers drop tabs and newlines in a URL, so `/\t/host` would open `//host`. */
export function isInAppPath(href: string): boolean {
  if (!href.startsWith("/") || href.startsWith("//") || href.includes("\\")) return false;
  return ![...href].some((char) => {
    const code = char.charCodeAt(0);
    return code < 0x20 || code === 0x7f;
  });
}

export function ottoStatusFromWire(wire: OttoStatusWire): OttoStatus {
  return {
    sessionId: wire.session_id,
    // An unknown state from a newer server reads as ready rather than breaking the page.
    state: OTTO_STATES.includes(wire.state) ? wire.state : "ready",
    offlineReason: wire.offline_reason ?? null,
    needsYouCount: Math.max(0, wire.needs_you_count),
    unread: wire.unread,
    unreadItemId: wire.unread ? (wire.unread_item_id ?? null) : null,
    unreadPreview: wire.unread_preview?.trim() || null,
    firstRun: wire.first_run,
  };
}

/** Rows with a kind this client doesn't know are dropped, not shown half-rendered. */
export function needsYouFromWire(rows: NeedsYouItemWire[]): NeedsYouItem[] {
  return rows
    .filter((row) => NEEDS_YOU_KINDS.includes(row.kind))
    .map((row) => ({
      id: row.id,
      kind: row.kind,
      title: row.title,
      where: row.where ?? null,
      waitingSinceMs: row.waiting_since * 1000,
      why: row.why ?? null,
      // Only in-app paths: an absolute URL from the server is not followed.
      href: row.href && isInAppPath(row.href) ? row.href : null,
      refs: {
        ticketId: row.refs?.ticket_id ?? null,
        sessionId: row.refs?.session_id ?? null,
        elicitationId: row.refs?.elicitation_id ?? null,
      },
    }));
}

export function needsYouListFromWire(wire: NeedsYouListWire): NeedsYouList {
  return {
    items: needsYouFromWire(wire.items),
    hasMore: wire.has_more === true,
    dismissed: needsYouFromWire(Array.isArray(wire.dismissed) ? wire.dismissed : []),
  };
}

/** The kinds of nudge a suggestion can be about. */
export const SUGGESTION_KINDS = [
  "brief",
  "ask_waiting",
  "session_waiting",
  "automation_failing",
  "ticket_stalled",
  "sessions_idle",
] as const;
export type SuggestionKind = (typeof SUGGESTION_KINDS)[number];

export function isSuggestionKind(value: unknown): value is SuggestionKind {
  return (SUGGESTION_KINDS as readonly unknown[]).includes(value);
}

/** A suggestion the person snoozed or dismissed; `untilMs` is when a snooze ends. */
export interface SuggestionState {
  state: "snoozed" | "dismissed";
  untilMs: number | null;
}

/** A suggestion's state as `GET /v1/assistant/rules` lists it, keyed by suggestion id. */
export interface SuggestionStateWire {
  state: string;
  /** Unix epoch seconds; null for a dismissal. */
  until: number | null;
}

export function suggestionStateFromWire(wire: SuggestionStateWire): SuggestionState | null {
  if (wire.state !== "snoozed" && wire.state !== "dismissed") return null;
  return { state: wire.state, untilMs: typeof wire.until === "number" ? wire.until * 1000 : null };
}

/** A snooze whose time has passed counts as no state. */
export function liveSuggestionState(
  state: SuggestionState | undefined,
  nowMs: number = Date.now(),
): SuggestionState | undefined {
  if (state === undefined) return undefined;
  const snoozeEnded = state.state === "snoozed" && state.untilMs !== null && state.untilMs <= nowMs;
  return snoozeEnded ? undefined : state;
}

/** When a snoozed Needs-you item comes back. */
export type SnoozeChoice = "hour" | "tomorrow" | "next_week";

const MORNING_HOUR = 9;

/** The local time a snooze ends: in an hour, tomorrow at 9, or next Monday at 9. */
export function snoozeUntil(choice: SnoozeChoice, now: Date = new Date()): Date {
  if (choice === "hour") return new Date(now.getTime() + 60 * 60 * 1000);
  const until = new Date(now);
  until.setHours(MORNING_HOUR, 0, 0, 0);
  if (choice === "tomorrow") {
    until.setDate(until.getDate() + 1);
    return until;
  }
  const daysToMonday = (8 - until.getDay()) % 7 || 7;
  until.setDate(until.getDate() + daysToMonday);
  return until;
}

/** How much of Otto's chat the page loads: its newest items, enough for recent days. */
export const OTTO_CHAT_WINDOW = 200;

async function readJson<T>(res: Response): Promise<T> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

/** Otto's status without creating Otto: what the sidebar and notifications poll on every page. */
export async function getOttoStatus(): Promise<OttoStatus> {
  const res = await authenticatedFetch("/v1/assistant?provision=false");
  return ottoStatusFromWire(await readJson<OttoStatusWire>(res));
}

/** Open Otto: the first open creates the person's Otto session, later ones return it. */
export async function openOtto(): Promise<OttoStatus> {
  const res = await authenticatedFetch("/v1/assistant");
  return ottoStatusFromWire(await readJson<OttoStatusWire>(res));
}

export async function listNeedsYou(): Promise<NeedsYouList> {
  const res = await authenticatedFetch("/v1/assistant/needs-you");
  return needsYouListFromWire(await readJson<NeedsYouListWire>(res));
}

/** Otto's chat, oldest first. */
export async function listOttoItems(sessionId: string): Promise<ConversationItem[]> {
  return (await fetchSessionItemsPage(sessionId, { limit: OTTO_CHAT_WINDOW })).items;
}

/** Send the person's message, with any images uploaded to Otto's session first. */
export async function sendToOtto(
  sessionId: string,
  text: string,
  images: File[] = [],
): Promise<void> {
  const uploaded = await Promise.all(images.map((image) => uploadFile(sessionId, image)));
  await postEvent(sessionId, {
    type: "message",
    data: {
      role: "user",
      content: [
        ...(text ? [{ type: "input_text" as const, text }] : []),
        ...uploaded.map((file) => ({
          type: "input_image" as const,
          file_id: file.id,
          filename: file.filename,
        })),
      ],
    },
  });
}

/** `GET /v1/assistant/notifications`. */
export async function getOttoNotificationPrefs(): Promise<OttoNotificationPrefs> {
  const res = await authenticatedFetch("/v1/assistant/notifications");
  return notificationPrefsFromWire(await readJson<Partial<OttoNotificationPrefsWire>>(res));
}

/** `PATCH /v1/assistant/notifications` with only the changed fields; returns the full result. */
export async function saveOttoNotificationPrefs(
  patch: OttoNotificationPrefsPatch,
): Promise<OttoNotificationPrefs> {
  const res = await authenticatedFetch("/v1/assistant/notifications", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(notificationPrefsPatchToWire(patch)),
  });
  return notificationPrefsFromWire(await readJson<Partial<OttoNotificationPrefsWire>>(res));
}

/** How Otto's own session asks: as today, or, the person's choice, routine changes go ahead. */
export type OttoPermissionMode = "default" | "auto";

export const OTTO_PERMISSION_MODE_OPTIONS: readonly { value: OttoPermissionMode; label: string }[] =
  [
    { value: "default", label: "Ask" },
    { value: "auto", label: "Auto" },
  ];

function permissionModeFromWire(body: { mode?: unknown }): OttoPermissionMode {
  return body.mode === "auto" ? "auto" : "default";
}

/** `GET /v1/assistant/permission-mode`. */
export async function getOttoPermissionMode(): Promise<OttoPermissionMode> {
  const res = await authenticatedFetch("/v1/assistant/permission-mode");
  return permissionModeFromWire(await readJson<{ mode?: unknown }>(res));
}

/** `PATCH /v1/assistant/permission-mode`: only the person can change it, never Otto. */
export async function saveOttoPermissionMode(
  mode: OttoPermissionMode,
): Promise<OttoPermissionMode> {
  const res = await authenticatedFetch("/v1/assistant/permission-mode", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  return permissionModeFromWire(await readJson<{ mode?: unknown }>(res));
}

/** The "Ask first" cards waiting on the person in Otto's session. */
export async function listOttoPrompts(sessionId: string): Promise<OttoPrompt[]> {
  return ottoPromptsFromPending((await getSessionSlim(sessionId)).pendingElicitations ?? []);
}

/** Confirm or cancel an "Ask first" card, through the person's own approval route. */
export async function answerOttoPrompt(
  sessionId: string,
  elicitationId: string,
  action: "accept" | "decline",
): Promise<void> {
  await approve(sessionId, elicitationId, { action });
}

/** `POST /v1/assistant/seen {item_id}`: the person has seen the chat up to this item. The
 * server keeps the newest position, so an older id changes nothing. */
export async function markOttoSeen(itemId: string): Promise<void> {
  const res = await authenticatedFetch("/v1/assistant/seen", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ item_id: itemId }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/** `POST /v1/assistant/opened`: the person opened Otto's page, counted for Otto's metrics. The
 * server keeps one a day, and a failure is ignored so it never gets in the person's way. */
export async function markOttoOpened(): Promise<void> {
  try {
    await authenticatedFetch("/v1/assistant/opened", { method: "POST" });
  } catch {
    // Not counting a visit is fine.
  }
}

/** `POST /v1/assistant/needs-you/{id}/snooze {until, choice}`; `until` is epoch seconds. */
export async function snoozeNeedsYou(
  itemId: string,
  until: Date,
  choice: SnoozeChoice,
): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/assistant/needs-you/${encodeURIComponent(itemId)}/snooze`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ until: Math.floor(until.getTime() / 1000), choice }),
    },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/**
 * `POST` (dismiss) or `DELETE` (bring back) `/v1/assistant/needs-you/{id}/dismiss`. A dismissed
 * item stays hidden until its ticket or session asks something new; the ask itself stays open.
 */
export async function setNeedsYouDismissed(itemId: string, dismissed: boolean): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/assistant/needs-you/${encodeURIComponent(itemId)}/dismiss`,
    { method: dismissed ? "POST" : "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/**
 * Run a "you do it" card's action from the person's browser, as their own request, on the
 * board its project uses. Otto only drafted it. *text* is the reply as the person edited it.
 */
export async function runOttoPersonAction(action: OttoPersonAction, text?: string): Promise<void> {
  const { project } = action;
  if (action.action === "factory_on") {
    await factoryApi.setFactoryEnabled(project.id, true);
    return;
  }
  const onFactory = project.board === "factory";
  const ticketId = action.ticket.id;
  if (action.action === "post_comment") {
    const reply = text ?? action.text;
    if (onFactory) await factoryApi.commentOnTicket(project.id, ticketId, reply);
    else await boardApi.commentOnTicket(project.id, ticketId, { text: reply });
    return;
  }
  const add_labels = [{ key: action.label, value: "" }];
  if (onFactory) await factoryApi.updateTicket(project.id, ticketId, { add_labels });
  else await boardApi.updateTicket(project.id, ticketId, { add_labels });
}

/** One thing the person told Otto to show less of, as `GET /v1/assistant/rules` lists it. */
export interface OttoRuleWire {
  id: string;
  text: string;
  trigger_kind: string | null;
  project_id: string | null;
  from_suggestion: string | null;
  created_at: number;
  updated_at: number;
}

export interface OttoRule {
  id: string;
  text: string;
  /** The kind of nudge the rule covers, or null when it isn't limited to one. */
  triggerKind: SuggestionKind | null;
  projectId: string | null;
  /** The suggestion the rule was made from, if any. */
  fromSuggestion: string | null;
}

export function ottoRuleFromWire(wire: OttoRuleWire): OttoRule {
  return {
    id: wire.id,
    text: wire.text,
    triggerKind: isSuggestionKind(wire.trigger_kind) ? wire.trigger_kind : null,
    projectId: wire.project_id ?? null,
    fromSuggestion: wire.from_suggestion ?? null,
  };
}

/** `GET /v1/assistant/rules`. */
export interface OttoRulesWire {
  rules: OttoRuleWire[];
  suggestions?: Record<string, SuggestionStateWire>;
}

export interface OttoRules {
  rules: OttoRule[];
  /** Snoozed and dismissed suggestions, by suggestion id. */
  suggestions: Record<string, SuggestionState>;
}

export function ottoRulesFromWire(wire: OttoRulesWire): OttoRules {
  return {
    rules: wire.rules.map(ottoRuleFromWire),
    suggestions: Object.fromEntries(
      Object.entries(wire.suggestions ?? {}).flatMap(
        ([suggestionId, state]): [string, SuggestionState][] => {
          const mapped = suggestionStateFromWire(state);
          return mapped ? [[suggestionId, mapped]] : [];
        },
      ),
    ),
  };
}

/** What a "Less like this" answer saves; `fromSuggestion` is the suggestion it came from. */
export interface NewOttoRule {
  text: string;
  triggerKind?: SuggestionKind;
  projectId?: string;
  fromSuggestion?: string;
}

/** The longest rule text the server keeps, in characters. */
export const RULE_TEXT_MAX_CHARS = 200;

/** Rule text the server accepts: 1 to 200 characters once trimmed. */
export function isValidRuleText(text: string): boolean {
  const trimmed = text.trim();
  return trimmed !== "" && [...trimmed].length <= RULE_TEXT_MAX_CHARS;
}

/** *text* on one line, cut to fit a rule, with an ellipsis when it was cut. */
export function clipRuleText(text: string): string {
  const line = text.split(/\s+/).filter(Boolean).join(" ");
  const chars = [...line];
  return chars.length <= RULE_TEXT_MAX_CHARS
    ? line
    : `${chars.slice(0, RULE_TEXT_MAX_CHARS - 1).join("")}…`;
}

/** `GET /v1/assistant/rules`: the person's rules and the states of their suggestions. */
export async function getOttoRules(): Promise<OttoRules> {
  const res = await authenticatedFetch("/v1/assistant/rules");
  return ottoRulesFromWire(await readJson<OttoRulesWire>(res));
}

/** `POST /v1/assistant/suggestions/{id}/snooze`; `until` is epoch seconds. */
export async function snoozeSuggestion(
  suggestionId: string,
  until: Date,
  choice: SnoozeChoice,
): Promise<SuggestionState> {
  const res = await authenticatedFetch(
    `/v1/assistant/suggestions/${encodeURIComponent(suggestionId)}/snooze`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ until: Math.floor(until.getTime() / 1000), choice }),
    },
  );
  return (
    suggestionStateFromWire(await readJson<SuggestionStateWire>(res)) ?? {
      state: "snoozed",
      untilMs: until.getTime(),
    }
  );
}

/** `POST /v1/assistant/suggestions/{id}/dismiss`. */
export async function dismissSuggestion(suggestionId: string): Promise<SuggestionState> {
  const res = await authenticatedFetch(
    `/v1/assistant/suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    },
  );
  return (
    suggestionStateFromWire(await readJson<SuggestionStateWire>(res)) ?? {
      state: "dismissed",
      untilMs: null,
    }
  );
}

/** `POST /v1/assistant/rules`: saves a rule in the person's words. */
export async function createOttoRule(rule: NewOttoRule): Promise<OttoRule> {
  const res = await authenticatedFetch("/v1/assistant/rules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // Unset fields are left out of the JSON.
    body: JSON.stringify({
      text: rule.text,
      trigger_kind: rule.triggerKind,
      project_id: rule.projectId,
      from_suggestion: rule.fromSuggestion,
    }),
  });
  return ottoRuleFromWire(await readJson<OttoRuleWire>(res));
}

/** `PATCH /v1/assistant/rules/{id}` with the new text. */
export async function updateOttoRule(ruleId: string, text: string): Promise<OttoRule> {
  const res = await authenticatedFetch(`/v1/assistant/rules/${encodeURIComponent(ruleId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  return ottoRuleFromWire(await readJson<OttoRuleWire>(res));
}

/** `DELETE /v1/assistant/rules/{id}`. */
export async function deleteOttoRule(ruleId: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/assistant/rules/${encodeURIComponent(ruleId)}`, {
    method: "DELETE",
  });
  await readJson<{ deleted: boolean }>(res);
}
