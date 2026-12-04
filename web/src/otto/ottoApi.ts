// Otto, the person's assistant: its status, its Needs-you list and its chat.
//
// Every read and write goes through the functions below. They serve stub data until
// the server's assistant routes exist; the `*Wire` types are the shapes proposed for
// those routes, and the `*FromWire` mappers are what the live client will reuse.
import type { ConversationItem, FunctionCallItem, MessageItem } from "@/lib/conversationItems";

/** Whether Otto's session can take a turn right now. */
export type OttoState = "ready" | "starting" | "working" | "offline";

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
}

export interface NeedsYouList {
  items: NeedsYouItem[];
  /** The server has more than it sent; they appear as these are cleared. */
  hasMore: boolean;
}

const OTTO_STATES: readonly OttoState[] = ["ready", "starting", "working", "offline"];
const NEEDS_YOU_KINDS: readonly NeedsYouKind[] = [
  "decision",
  "approval",
  "blocked",
  "reminder",
  "flagged",
  "unreachable",
];

export function ottoStatusFromWire(wire: OttoStatusWire): OttoStatus {
  return {
    sessionId: wire.session_id,
    // An unknown state from a newer server reads as ready rather than breaking the page.
    state: OTTO_STATES.includes(wire.state) ? wire.state : "ready",
    offlineReason: wire.offline_reason ?? null,
    needsYouCount: Math.max(0, wire.needs_you_count),
    unread: wire.unread,
    unreadItemId: wire.unread ? (wire.unread_item_id ?? null) : null,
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
      href: row.href && row.href.startsWith("/") ? row.href : null,
      refs: {
        ticketId: row.refs?.ticket_id ?? null,
        sessionId: row.refs?.session_id ?? null,
        elicitationId: row.refs?.elicitation_id ?? null,
      },
    }));
}

export function needsYouListFromWire(wire: NeedsYouListWire): NeedsYouList {
  return { items: needsYouFromWire(wire.items), hasMore: wire.has_more === true };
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

// ── Stub data ─────────────────────────────────────────────────────────────
// A small, self-consistent workspace so the page can be built and tested before the
// server routes exist. Replies say plainly that this is a preview.

export const OTTO_STUB_SESSION_ID = "otto-preview";
const STUB_RESPONSE = "otto-preview-response";

function stubMessage(
  id: string,
  role: MessageItem["role"],
  text: string,
  createdAt: number,
  extra: Partial<MessageItem> = {},
): MessageItem {
  return {
    id,
    type: "message",
    response_id: STUB_RESPONSE,
    status: "completed",
    role,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
    created_at: createdAt,
    ...extra,
  };
}

function stubCall(id: string, name: string, args: unknown, createdAt: number): FunctionCallItem {
  return {
    id,
    type: "function_call",
    response_id: STUB_RESPONSE,
    status: "completed",
    name,
    arguments: JSON.stringify(args),
    call_id: `${id}-call`,
    created_at: createdAt,
  };
}

function initialStubItems(nowS: number): ConversationItem[] {
  const earlier = nowS - 40 * 60;
  return [
    stubMessage(
      "stub-1",
      "user",
      "Ask the web-app Lead to start T-12's build once I approve the design.",
      earlier,
    ),
    stubCall("stub-2", "assistant_project_read", { project: "web-app" }, earlier + 5),
    stubCall(
      "stub-3",
      "assistant_send",
      { to: "web-app Lead", text: "Please start T-12's build once the owner approves." },
      earlier + 8,
    ),
    stubMessage("stub-4", "assistant", "Done. I've asked the web-app Lead.", earlier + 10),
    // A background turn: the doorbell, Otto reading its mail, then what it told the person.
    stubMessage(
      "stub-5",
      "user",
      "You have new mail; read it with assistant_mail.",
      earlier + 960,
      {
        is_meta: true,
      },
    ),
    stubCall("stub-6", "assistant_mail", { since: 0 }, earlier + 962),
    stubMessage(
      "stub-7",
      "assistant",
      "The Lead says the build is queued. Reply to confirm receipt.",
      earlier + 964,
    ),
    stubCall(
      "stub-8",
      "tell_person",
      {
        text: "The Lead replied: T-12's build is queued and starts as soon as you approve the design.",
        refs: [{ direction: "from", label: "web-app Lead", at: earlier + 958 }],
      },
      earlier + 966,
    ),
  ];
}

function initialStubNeedsYou(nowS: number): NeedsYouItemWire[] {
  return [
    {
      id: "needs-1",
      kind: "decision",
      title: "Choose a branch base",
      where: "web-app · T-14",
      waiting_since: nowS - 60 * 60,
      why: "The Platform Engineer is blocked until you pick.",
      href: "/tickets/T-14",
    },
    {
      id: "needs-2",
      kind: "approval",
      title: "Approve: run `pnpm build`",
      where: "Fix flaky test",
      waiting_since: nowS - 5 * 60,
      why: null,
      href: "/c/stub-fix-flaky-test",
      refs: { session_id: "stub-fix-flaky-test", elicitation_id: "stub-approval" },
    },
    {
      id: "needs-3",
      kind: "reminder",
      title: "Review the Otto design",
      where: "web-app · T-12",
      waiting_since: nowS - 10 * 60,
      why: null,
      href: "/tickets/T-12",
    },
  ];
}

interface StubStore {
  items: ConversationItem[];
  needsYou: NeedsYouItemWire[];
  sent: number;
}

let stub: StubStore | null = null;

function stubStore(): StubStore {
  if (stub === null) {
    const nowS = Math.floor(Date.now() / 1000);
    stub = { items: initialStubItems(nowS), needsYou: initialStubNeedsYou(nowS), sent: 0 };
  }
  return stub;
}

/** Forget the stub's sent messages and snoozes. */
export function resetOttoStub(): void {
  stub = null;
}

// ── Client ────────────────────────────────────────────────────────────────

export async function getOttoStatus(): Promise<OttoStatus> {
  const store = stubStore();
  return ottoStatusFromWire({
    session_id: OTTO_STUB_SESSION_ID,
    state: "ready",
    needs_you_count: store.needsYou.length,
    unread: false,
    first_run: store.items.length === 0,
  });
}

export async function listNeedsYou(): Promise<NeedsYouList> {
  return needsYouListFromWire({ items: stubStore().needsYou, has_more: false });
}

export async function listOttoItems(_sessionId: string): Promise<ConversationItem[]> {
  return [...stubStore().items];
}

export async function sendToOtto(text: string): Promise<void> {
  const store = stubStore();
  store.sent += 1;
  const nowS = Math.floor(Date.now() / 1000);
  store.items.push(
    stubMessage(`stub-sent-${store.sent}`, "user", text, nowS),
    stubMessage(
      `stub-reply-${store.sent}`,
      "assistant",
      "I'm not connected yet in this preview, so I can't act on that. I've kept your message.",
      nowS,
    ),
  );
}

/** `POST /v1/assistant/seen {item_id}`: the person has seen the chat up to this item. The
 * server keeps the newest position, so an older id changes nothing. */
export async function markOttoSeen(_itemId: string): Promise<void> {
  // The stub has no unread state to clear.
}

/** `POST /v1/assistant/needs-you/{id}/snooze {until, choice}`. */
export async function snoozeNeedsYou(
  itemId: string,
  _until: Date,
  _choice: SnoozeChoice,
): Promise<void> {
  const store = stubStore();
  store.needsYou = store.needsYou.filter((row) => row.id !== itemId);
}
