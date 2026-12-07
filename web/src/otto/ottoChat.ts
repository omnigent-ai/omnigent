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
import { isInAppPath } from "./ottoApi";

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

/** M3 ("ask first") previews a change Otto will make once confirmed; M4 ("you do it") hands
 * the person something only they can do. Both link straight to the item for now. */
export interface OttoCard {
  kind: "ask_first" | "you_do_it";
  title: string;
  fields: { label: string; value: string }[];
  /** Who asked for it, when an agent did. */
  requestedBy: string | null;
  actions: { label: string; href: string }[];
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
  };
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
        if (card) turn.entries.push({ kind: "card", id: item.id, card });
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

/** What Otto adds under one message in the normal session chat. */
export interface OttoTranscriptExtras {
  receipts: OttoReceipt[];
  cards: { id: string; card: OttoCard }[];
}

/** How Otto's session reads in the normal session chat. */
export interface OttoTranscriptView {
  /** Items left out: background work Otto didn't tell the person, and its own speaking calls. */
  hiddenItemIds: Set<string>;
  /** Receipts and cards, keyed by the shown item they sit under. */
  extrasByItemId: Map<string, OttoTranscriptExtras>;
}

function extrasFor(view: OttoTranscriptView, itemId: string): OttoTranscriptExtras {
  let extras = view.extrasByItemId.get(itemId);
  if (!extras) {
    extras = { receipts: [], cards: [] };
    view.extrasByItemId.set(itemId, extras);
  }
  return extras;
}

/**
 * Otto's session as the normal chat shows it. Background turns show only what Otto told
 * the person; `tell_person` and `assistant_propose` calls are shown as their message and
 * card instead of as tool calls. A card sits under the last shown item before it.
 */
export function ottoTranscriptView(items: ConversationItem[]): OttoTranscriptView {
  const view: OttoTranscriptView = { hiddenItemIds: new Set(), extrasByItemId: new Map() };
  const told = toldTexts(items);
  const speakingCalls = new Set<string>();
  let background = false;
  let started = false;
  let anchor: string | null = null;
  const waitingCards: { id: string; card: OttoCard }[] = [];
  const hide = (item: ConversationItem) => view.hiddenItemIds.add(item.id);
  const show = (item: ConversationItem) => {
    anchor = item.id;
    if (waitingCards.length) extrasFor(view, item.id).cards.push(...waitingCards.splice(0));
  };

  for (const item of items) {
    if (isMessageItem(item) && item.role === "user") {
      if (item.is_meta === true) {
        if (!(item.user_authored === true && started && !background)) background = true;
        hide(item);
      } else if (automaticContentKind(item.content) !== null) {
        background = true;
        hide(item);
      } else {
        // Cards after the person's message wait for Otto's next shown item.
        background = false;
        anchor = null;
      }
      started = true;
      continue;
    }
    if (isFunctionCallItem(item)) {
      const name = baseToolName(item.name);
      if (name === TELL_PERSON_TOOL || name === PROPOSE_TOOL) {
        speakingCalls.add(item.call_id);
        hide(item);
        const card = name === PROPOSE_TOOL ? cardFromArguments(parseArguments(item)) : null;
        if (card) {
          const entry = { id: item.id, card };
          if (anchor) extrasFor(view, anchor).cards.push(entry);
          else waitingCards.push(entry);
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
      continue;
    }
    show(item);
    if (isTold && isMessageItem(item)) {
      const refs = item.content.filter(isReceiptBlock);
      if (refs.length) extrasFor(view, item.id).receipts.push(...receiptsFromRefs(refs, item.id));
    }
  }
  return view;
}
