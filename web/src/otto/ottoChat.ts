// What Otto's chat shows, derived from its session's items.
//
// A turn starts at each user-role message. The person's own messages start a visible
// turn. Input no person wrote starts a background turn: a hidden message the server wrote
// (`is_meta`, not `user_authored`) such as the doorbell, another session's message, a
// ticket update or a system marker. A background turn shows only what Otto chose to tell
// the person: `tell_person` messages and `assistant_propose` cards. Its other text, tool
// calls and replies to agents belong in Activity, never in the chat.
//
// The server writes each `tell_person` as its own assistant message, its text followed by a
// receipt block per reference, and only when the call is valid. That message is what shows:
// it carries `origin: "tell_person"`, or, from a server without the marker, the call's text.
import type { ConversationItem, FunctionCallItem, MessageItem } from "@/lib/conversationItems";
import { automaticContentKind } from "@/lib/backgroundTurns";
import {
  isErrorItem,
  isFunctionCallItem,
  isFunctionCallOutputItem,
  isMessageItem,
} from "@/lib/conversationItems";
import { parseToolOutput } from "@/lib/toolValue";
import { type SuggestionKind, isInAppPath, isSuggestionKind } from "./ottoApi";

export const TELL_PERSON_TOOL = "tell_person";
export const PROPOSE_TOOL = "assistant_propose";
export const SEND_TOOL = "assistant_send";
/** The origin of the message the server writes for each `tell_person`. */
export const TELL_ORIGIN = "tell_person";

/** One quiet line under an Otto message: who it messaged or heard from. */
export interface OttoReceipt {
  id: string;
  direction: "to" | "from";
  label: string;
  atMs: number | null;
}

/** The sign-offs a "you do it" card can offer, as the server allows them. */
export const PERSON_SIGN_OFF_LABELS = ["risk-ok", "product-ok", "owner-ok", "push-ok"] as const;
export type PersonSignOffLabel = (typeof PERSON_SIGN_OFF_LABELS)[number];

/** The project a person-only action touches, as the person reads it. */
export interface PersonActionProject {
  id: string;
  name: string;
  /** Which ticket routes serve it: Factory's or the feature board's. */
  board: "factory" | "board";
}

export interface PersonActionTicket {
  id: string;
  title: string;
  /** The feature board's ticket number, such as 12 for T-12. */
  number: number | null;
  /** The ticket on its project's board, in the app. */
  href: string | null;
}

/** What a sign-off answers, from the server's own read of the ticket. */
export interface PersonSignOffContext {
  /** The ticket's open question or ask, or null when it has none. */
  ask: string | null;
  /** The commit its `approved` label names, or null when there is none. */
  approved: string | null;
}

/** Something only the person can do, which their own button runs as their request. */
export type OttoPersonAction =
  | {
      action: "post_comment";
      project: PersonActionProject;
      ticket: PersonActionTicket;
      text: string;
    }
  | {
      action: "sign_off";
      project: PersonActionProject;
      ticket: PersonActionTicket & PersonSignOffContext;
      label: PersonSignOffLabel;
    }
  | { action: "factory_on"; project: PersonActionProject };

/** A suggestion Otto attaches to a message it told the person, with what it is based on. */
export interface OttoSuggestion {
  id: string;
  text: string;
  why: string | null;
  /** In-app links only. */
  sources: { label: string; href: string }[];
  trigger: { kind: SuggestionKind; subject: string | null };
}

/** The most suggestions shown under one message. */
const MAX_SUGGESTIONS = 3;

/** M3 ("ask first") previews a change Otto will make once confirmed; M4 ("you do it") hands
 * the person something only they can do: a link to the item, and maybe a button for it. */
export interface OttoCard {
  kind: "ask_first" | "you_do_it";
  title: string;
  fields: { label: string; value: string }[];
  /** Who asked for it, when an agent did. */
  requestedBy: string | null;
  actions: { label: string; href: string }[];
  /** Only from the server's checked card, never from Otto's own arguments. */
  personAction: OttoPersonAction | null;
}

/** One tool call in a turn's collapsed status line. */
export interface OttoStatusStep {
  id: string;
  label: string;
}

export type OttoChatEntry =
  | { kind: "person"; id: string; text: string; atMs: number | null }
  | {
      kind: "otto";
      id: string;
      text: string;
      receipts: OttoReceipt[];
      suggestions: OttoSuggestion[];
      atMs: number | null;
      background: boolean;
    }
  | { kind: "status"; id: string; steps: OttoStatusStep[] }
  | { kind: "card"; id: string; card: OttoCard }
  | { kind: "error"; id: string; text: string };

/** Harness tool names can carry a server prefix, such as `mcp__omnigent__tell_person`. */
export function baseToolName(name: string): string {
  return name.split("__").pop() ?? name;
}

function parseArguments(call: FunctionCallItem): Record<string, unknown> {
  try {
    const parsed: unknown = JSON.parse(call.arguments);
    return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function stringField(args: Record<string, unknown>, key: string): string | null {
  const value = args[key];
  return typeof value === "string" && value.trim() !== "" ? value : null;
}

function messageText(item: MessageItem): string {
  return item.content
    .map((block) => (block.type === "input_text" || block.type === "output_text" ? block.text : ""))
    .join("")
    .trim();
}

function itemTimeMs(item: ConversationItem): number | null {
  return typeof item.created_at === "number" ? item.created_at * 1000 : null;
}

function isReceiptBlock(block: unknown): boolean {
  return block !== null && typeof block === "object" && "type" in block && block.type === "receipt";
}

/** The texts Otto passed to `tell_person`, as the server writes them. */
function toldTexts(items: ConversationItem[]): Set<string> {
  const texts = new Set<string>();
  for (const item of items) {
    if (!isFunctionCallItem(item) || baseToolName(item.name) !== TELL_PERSON_TOOL) continue;
    const text = stringField(parseArguments(item), "text");
    if (text) texts.add(text.trim());
  }
  return texts;
}

function receiptsFromRefs(value: unknown, itemId: string): OttoReceipt[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((ref, index): OttoReceipt[] => {
    if (ref === null || typeof ref !== "object") return [];
    const record = ref as Record<string, unknown>;
    const label = typeof record.label === "string" ? record.label.trim() : "";
    if (label === "" || (record.direction !== "to" && record.direction !== "from")) return [];
    return [
      {
        id: `${itemId}-ref-${index}`,
        direction: record.direction,
        label,
        atMs: typeof record.at === "number" ? record.at * 1000 : null,
      },
    ];
  });
}

function sourcesFromValue(value: unknown): OttoSuggestion["sources"] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((source): OttoSuggestion["sources"] => {
    if (source === null || typeof source !== "object") return [];
    const record = source as Record<string, unknown>;
    const label = stringField(record, "label");
    const href = stringField(record, "href");
    return label !== null && href !== null && isInAppPath(href) ? [{ label, href }] : [];
  });
}

/** One `suggestion` block the server wrote, or null when it's malformed. */
function suggestionFromBlock(block: unknown): OttoSuggestion | null {
  if (block === null || typeof block !== "object") return null;
  const record = block as Record<string, unknown>;
  if (record.type !== "suggestion") return null;
  const id = stringField(record, "id");
  const text = stringField(record, "text");
  const trigger =
    record.trigger !== null && typeof record.trigger === "object"
      ? (record.trigger as Record<string, unknown>)
      : null;
  const kind = trigger?.kind;
  if (id === null || text === null || trigger === null || !isSuggestionKind(kind)) return null;
  return {
    id,
    text,
    why: stringField(record, "why"),
    sources: sourcesFromValue(record.sources),
    trigger: { kind, subject: stringField(trigger, "subject") },
  };
}

/** The suggestions a told message carries: malformed ones dropped, at most three kept. */
function suggestionsFromContent(content: readonly unknown[]): OttoSuggestion[] {
  return content
    .flatMap((block) => {
      const suggestion = suggestionFromBlock(block);
      return suggestion ? [suggestion] : [];
    })
    .slice(0, MAX_SUGGESTIONS);
}

function cardFromArguments(args: Record<string, unknown>): OttoCard | null {
  const title = stringField(args, "title");
  if (title === null || (args.kind !== "ask_first" && args.kind !== "you_do_it")) return null;
  const fields = Array.isArray(args.fields)
    ? args.fields.flatMap((field) => {
        if (field === null || typeof field !== "object") return [];
        const record = field as Record<string, unknown>;
        return typeof record.label === "string" && typeof record.value === "string"
          ? [{ label: record.label, value: record.value }]
          : [];
      })
    : [];
  const actions = Array.isArray(args.actions)
    ? args.actions.flatMap((action) => {
        if (action === null || typeof action !== "object") return [];
        const record = action as Record<string, unknown>;
        // Only in-app links: a card never sends the person off the server.
        return typeof record.label === "string" &&
          typeof record.href === "string" &&
          isInAppPath(record.href)
          ? [{ label: record.label, href: record.href }]
          : [];
      })
    : [];
  return {
    kind: args.kind,
    title,
    fields,
    requestedBy: stringField(args, "requested_by"),
    actions,
    personAction: null,
  };
}

function objectOf(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function actionProject(value: unknown): PersonActionProject | null {
  const project = objectOf(value);
  if (!project) return null;
  const { id, name, board } = project;
  if (typeof id !== "string" || !id || typeof name !== "string") return null;
  return board === "factory" || board === "board" ? { id, name, board } : null;
}

function actionTicket(value: unknown): PersonActionTicket | null {
  const ticket = objectOf(value);
  if (!ticket || typeof ticket.id !== "string" || !ticket.id) return null;
  return {
    id: ticket.id,
    title: typeof ticket.title === "string" ? ticket.title : "",
    number: typeof ticket.number === "number" ? ticket.number : null,
    href: typeof ticket.href === "string" && isInAppPath(ticket.href) ? ticket.href : null,
  };
}

const COMMIT_SHA = /^[0-9a-f]{7,64}$/i;

function signOffContext(value: unknown): PersonSignOffContext {
  const ticket = objectOf(value);
  const ask = typeof ticket?.ask === "string" && ticket.ask.trim() ? ticket.ask.trim() : null;
  const approved =
    typeof ticket?.approved === "string" && COMMIT_SHA.test(ticket.approved)
      ? ticket.approved
      : null;
  return { ask, approved };
}

/**
 * The person-only action in the server's answer to `assistant_propose`. The server read its
 * project and ticket with the person's access; anything else, or a refused call, has none.
 */
export function personActionFromOutput(output: string | undefined): OttoPersonAction | null {
  if (output === undefined) return null;
  // Harnesses may wrap a tool's JSON in content blocks or a `result` field.
  const parsed = parseToolOutput(output);
  if (parsed.kind !== "json") return null;
  const card = objectOf(parsed.value);
  if (card?.object !== "assistant.card" || card.kind !== "you_do_it") return null;
  const action = objectOf(card.do);
  const project = actionProject(action?.project);
  if (!action || !project) return null;
  if (action.action === "factory_on") return { action: "factory_on", project };
  const ticket = actionTicket(action.ticket);
  if (!ticket) return null;
  if (action.action === "post_comment" && typeof action.text === "string" && action.text) {
    return { action: "post_comment", project, ticket, text: action.text };
  }
  const label = PERSON_SIGN_OFF_LABELS.find((known) => known === action.label);
  if (action.action === "sign_off" && label) {
    return {
      action: "sign_off",
      project,
      ticket: { ...ticket, ...signOffContext(action.ticket) },
      label,
    };
  }
  return null;
}

/** Each call's output, by its call id. */
function outputsByCall(items: ConversationItem[]): Map<string, string> {
  const outputs = new Map<string, string>();
  for (const item of items) {
    if (isFunctionCallOutputItem(item)) outputs.set(item.call_id, item.output);
  }
  return outputs;
}

const STEP_LABELS: Record<string, string> = {
  assistant_overview: "Looked over your projects",
  assistant_needs_you: "Checked what needs you",
  assistant_mail: "Read new messages",
  assistant_flag: "Flagged an item for you",
  assistant_unflag: "Cleared a flag",
  assistant_remind: "Set a reminder",
  sys_session_list: "Listed sessions",
  sys_session_get_info: "Looked at a session",
  sys_session_get_history: "Read a session",
  sys_project_list: "Listed projects",
};

/** A plain-words line for one tool call in the collapsed status. */
export function toolStepLabel(name: string, args: Record<string, unknown>): string {
  const base = baseToolName(name);
  if (base === SEND_TOOL) {
    const to = stringField(args, "to");
    return to ? `Messaged ${to}` : "Sent a message";
  }
  if (base === "assistant_project_read") {
    const project = stringField(args, "project");
    return project ? `Read ${project}` : "Read a project";
  }
  const known = STEP_LABELS[base];
  if (known) return known;
  const words = base
    .replace(/^(sys|assistant)_/, "")
    .replace(/_/g, " ")
    .trim();
  return words ? `Used ${words}` : "Used a tool";
}

type TurnKind = "person" | "background";

interface Turn {
  kind: TurnKind;
  entries: OttoChatEntry[];
  /** The turn's status line, once it has a tool call. */
  status: Extract<OttoChatEntry, { kind: "status" }> | null;
  sends: OttoReceipt[];
}

function closeTurn(turn: Turn | null, out: OttoChatEntry[]): void {
  if (turn === null) return;
  if (turn.sends.length > 0) {
    const lastOtto = [...turn.entries]
      .reverse()
      .find((entry): entry is Extract<OttoChatEntry, { kind: "otto" }> => entry.kind === "otto");
    if (lastOtto) lastOtto.receipts.push(...turn.sends);
  }
  out.push(...turn.entries);
}

/** The chat as the person sees it. */
export function toOttoChatEntries(items: ConversationItem[]): OttoChatEntry[] {
  const out: OttoChatEntry[] = [];
  const told = toldTexts(items);
  const outputs = outputsByCall(items);
  let turn: Turn | null = null;

  for (const item of items) {
    if (isMessageItem(item) && item.role === "user") {
      if (item.is_meta === true) {
        // Expanded skill text belongs to the person's turn; anything else the server
        // wrote, such as the doorbell, starts a background turn.
        if (item.user_authored === true && turn !== null) continue;
        closeTurn(turn, out);
        turn = { kind: "background", entries: [], status: null, sends: [] };
        continue;
      }
      closeTurn(turn, out);
      // Another session's message, a ticket update or a system marker: no person wrote it.
      if (automaticContentKind(item.content) !== null) {
        turn = { kind: "background", entries: [], status: null, sends: [] };
        continue;
      }
      turn = { kind: "person", entries: [], status: null, sends: [] };
      const text = messageText(item);
      if (text) turn.entries.push({ kind: "person", id: item.id, text, atMs: itemTimeMs(item) });
      continue;
    }
    // Items before any user message (none in practice) count as a background turn.
    turn ??= { kind: "background", entries: [], status: null, sends: [] };
    const background = turn.kind === "background";

    if (isFunctionCallItem(item)) {
      const name = baseToolName(item.name);
      const args = parseArguments(item);
      // Shown through the message the server writes for it.
      if (name === TELL_PERSON_TOOL) continue;
      if (name === PROPOSE_TOOL) {
        const card = cardFromArguments(args);
        if (card) {
          card.personAction = personActionFromOutput(outputs.get(item.call_id));
          turn.entries.push({ kind: "card", id: item.id, card });
        }
        continue;
      }
      if (background) continue;
      if (name === SEND_TOOL) {
        const to = stringField(args, "to");
        if (to)
          turn.sends.push({ id: item.id, direction: "to", label: to, atMs: itemTimeMs(item) });
      }
      if (turn.status === null) {
        turn.status = { kind: "status", id: `status-${item.id}`, steps: [] };
        turn.entries.push(turn.status);
      }
      turn.status.steps.push({ id: item.id, label: toolStepLabel(item.name, args) });
      continue;
    }

    if (isMessageItem(item) && item.role === "assistant") {
      const text = messageText(item);
      const isTold = item.origin === TELL_ORIGIN || told.has(text);
      if (text && (!background || isTold)) {
        turn.entries.push({
          kind: "otto",
          id: item.id,
          text,
          receipts: receiptsFromRefs(item.content.filter(isReceiptBlock), item.id),
          suggestions: isTold ? suggestionsFromContent(item.content) : [],
          atMs: itemTimeMs(item),
          background,
        });
      }
      continue;
    }
    if (background) continue;
    if (isErrorItem(item)) {
      turn.entries.push({ kind: "error", id: item.id, text: "Something went wrong on my side." });
    }
  }
  closeTurn(turn, out);
  return out;
}

/**
 * Whether the newest turn in Otto's session is one the person started, by the same rule the
 * chat uses: input no person wrote (the doorbell, another session's message) starts a
 * background turn, and expanded skill text stays in the person's turn.
 */
export function latestTurnIsPersons(items: ConversationItem[]): boolean {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (!isMessageItem(item) || item.role !== "user") continue;
    if (item.is_meta === true) {
      if (item.user_authored === true) continue;
      return false;
    }
    return automaticContentKind(item.content) === null;
  }
  return false;
}

/** A one-line summary of a turn's tool use, such as "Read web-app and 2 more". */
export function statusSummary(steps: OttoStatusStep[]): string {
  if (steps.length === 0) return "";
  if (steps.length === 1) return steps[0].label;
  return `${steps[0].label} and ${steps.length - 1} more`;
}

/** What Otto adds under one told message in the normal session chat. */
export interface OttoTranscriptExtras {
  receipts: OttoReceipt[];
  suggestions: OttoSuggestion[];
}

/** One turn of Otto's session: the person's, or one Otto started on its own. */
export interface OttoTurn {
  /** The person's message that opened it; null for a background turn. */
  openedBy: string | null;
  /** Its shown items' ids and its shown tool calls' call ids, which streamed rows also carry. */
  shown: Set<string>;
  /** Otto's cards, shown under the turn's last row. */
  cards: { id: string; card: OttoCard }[];
}

/** How Otto's session reads in the normal session chat. */
export interface OttoTranscriptView {
  /** Items left out: background work Otto didn't tell the person, and its own speaking calls. */
  hiddenItemIds: Set<string>;
  /** The hidden tool calls' call ids, so they stay hidden while they stream. */
  hiddenCallIds: Set<string>;
  /** Receipts and suggestions, keyed by the told message they sit under. */
  extrasByItemId: Map<string, OttoTranscriptExtras>;
  turns: OttoTurn[];
  /** Responses that only did background work; streamed rows carry the response id. */
  backgroundResponseIds: Set<string>;
  /** Responses with something the person's own turns show. */
  personResponseIds: Set<string>;
}

function extrasFor(view: OttoTranscriptView, itemId: string): OttoTranscriptExtras {
  let extras = view.extrasByItemId.get(itemId);
  if (!extras) {
    extras = { receipts: [], suggestions: [] };
    view.extrasByItemId.set(itemId, extras);
  }
  return extras;
}

function callIdOf(item: ConversationItem): string | null {
  return isFunctionCallItem(item) || isFunctionCallOutputItem(item) ? item.call_id : null;
}

/**
 * Otto's session as the normal chat shows it. Background turns show only what Otto told
 * the person; `tell_person` and `assistant_propose` calls are shown as their message and
 * card instead of as tool calls. A turn with nothing else to show keeps its propose calls,
 * so its cards still have a row to sit under.
 */
export function ottoTranscriptView(items: ConversationItem[]): OttoTranscriptView {
  const view: OttoTranscriptView = {
    hiddenItemIds: new Set(),
    hiddenCallIds: new Set(),
    extrasByItemId: new Map(),
    turns: [],
    backgroundResponseIds: new Set(),
    personResponseIds: new Set(),
  };
  const told = toldTexts(items);
  const outputs = outputsByCall(items);
  const speakingCalls = new Set<string>();
  const proposals = new Map<OttoTurn, ConversationItem[]>();
  let background = false;
  let turn: OttoTurn | null = null;
  const startTurn = (openedBy: string | null): OttoTurn => {
    const next: OttoTurn = { openedBy, shown: new Set(), cards: [] };
    view.turns.push(next);
    return next;
  };
  const hide = (item: ConversationItem) => {
    view.hiddenItemIds.add(item.id);
    const callId = callIdOf(item);
    if (callId) view.hiddenCallIds.add(callId);
  };
  const show = (into: OttoTurn, item: ConversationItem) => {
    view.hiddenItemIds.delete(item.id);
    into.shown.add(item.id);
    const callId = callIdOf(item);
    if (callId) {
      view.hiddenCallIds.delete(callId);
      into.shown.add(callId);
    }
  };

  for (const item of items) {
    if (isMessageItem(item) && item.role === "user") {
      if (item.is_meta === true) {
        // Expanded skill text stays in the person's turn; other hidden input starts Otto's own.
        if (!(item.user_authored === true && turn !== null && !background)) {
          background = true;
          turn = startTurn(null);
        }
        hide(item);
      } else if (automaticContentKind(item.content) !== null) {
        background = true;
        turn = startTurn(null);
        hide(item);
      } else {
        background = false;
        turn = startTurn(item.id);
      }
      continue;
    }
    turn ??= startTurn(null);
    if (isFunctionCallItem(item)) {
      const name = baseToolName(item.name);
      if (name === TELL_PERSON_TOOL || name === PROPOSE_TOOL) {
        speakingCalls.add(item.call_id);
        hide(item);
        const card = name === PROPOSE_TOOL ? cardFromArguments(parseArguments(item)) : null;
        if (card) {
          card.personAction = personActionFromOutput(outputs.get(item.call_id));
          turn.cards.push({ id: item.id, card });
          proposals.set(turn, [...(proposals.get(turn) ?? []), item]);
        }
        continue;
      }
    }
    if (isFunctionCallOutputItem(item) && speakingCalls.has(item.call_id)) {
      hide(item);
      continue;
    }
    const isTold =
      isMessageItem(item) &&
      item.role === "assistant" &&
      (item.origin === TELL_ORIGIN || told.has(messageText(item)));
    if (background && !isTold) {
      hide(item);
      if (item.response_id) view.backgroundResponseIds.add(item.response_id);
      continue;
    }
    show(turn, item);
    if (!background && !isTold && item.response_id) view.personResponseIds.add(item.response_id);
    if (isTold && isMessageItem(item)) {
      const refs = item.content.filter(isReceiptBlock);
      if (refs.length) extrasFor(view, item.id).receipts.push(...receiptsFromRefs(refs, item.id));
      const suggestions = suggestionsFromContent(item.content);
      if (suggestions.length) extrasFor(view, item.id).suggestions.push(...suggestions);
    }
  }
  for (const responseId of view.personResponseIds) view.backgroundResponseIds.delete(responseId);
  for (const [cardTurn, calls] of proposals) {
    if (cardTurn.shown.size > 0) continue;
    const callIds = new Set(calls.map((call) => callIdOf(call)));
    for (const item of items) {
      if (callIds.has(callIdOf(item))) show(cardTurn, item);
    }
  }
  return view;
}
