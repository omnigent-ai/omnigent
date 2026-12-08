// How Otto's session looks in the normal session chat: named Otto, its background work left
// out, and its receipts and cards under the messages they belong to.
import { type ReactNode, useMemo } from "react";

import type { ChatPresentation } from "@/components/chat/assistantPresentation";
import { OttoIcon } from "@/components/icons/OttoIcon";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { automaticContentKind } from "@/lib/backgroundTurns";
import type { AnyBlock } from "@/lib/blocks";
import type { ConversationItem } from "@/lib/conversationItems";
import type { Bubble } from "@/lib/renderItems";
import { OttoCardView, OttoChatHeader, OttoReceipts } from "./OttoChatView";
import {
  type OttoTranscriptView,
  type OttoTurn,
  TELL_ORIGIN,
  ottoTranscriptView,
} from "./ottoChat";
import { OttoPermissionPicker } from "./OttoPermissionPicker";
import { OttoSuggestionControls } from "./OttoSuggestionControls";

type AssistantRow = Extract<Bubble, { kind: "assistant" }>;

/** What a row shows: its saved item ids and, since streamed rows lack those, its call ids. */
function rowKeys(row: AssistantRow): string[] {
  return [
    ...(row.itemIds ?? []),
    ...row.items.flatMap((item) => (item.kind === "tool" ? [item.execution.callId] : [])),
  ];
}

/**
 * Each turn's last row, by its stable id. A row belongs to the turn of an item it shows, else
 * to the turn of the person's message above it.
 */
function lastRowOfTurns(bubbles: Bubble[], turns: OttoTurn[]): Map<OttoTurn, string> {
  const openers = new Map<string, OttoTurn>();
  const owners = new Map<string, OttoTurn>();
  const order = new Map<OttoTurn, number>();
  turns.forEach((turn, index) => {
    order.set(turn, index);
    if (turn.openedBy) openers.set(turn.openedBy, turn);
    for (const key of turn.shown) owners.set(key, turn);
  });
  const lastRow = new Map<OttoTurn, string>();
  let current: OttoTurn | null = null;
  for (const bubble of bubbles) {
    if (bubble.kind === "user") {
      // A message the items don't have yet opens a turn they don't have either.
      current = openers.get(bubble.itemId) ?? null;
      continue;
    }
    if (bubble.kind !== "assistant") continue;
    for (const key of rowKeys(bubble)) {
      const owner = owners.get(key);
      if (!owner) continue;
      lastRow.set(owner, bubble.stableId);
      if (current === null || (order.get(owner) ?? -1) > (order.get(current) ?? -1)) {
        current = owner;
      }
    }
    if (current) lastRow.set(current, bubble.stableId);
  }
  return lastRow;
}

/** Each shown row's receipts, cards and suggestions, keyed by the row's stable id. */
export function ottoRowExtras(
  bubbles: Bubble[],
  view: OttoTranscriptView,
  onOpenThread?: (counterpart: string) => void,
  sessionId: string | null = null,
): Map<string, ReactNode> {
  // Cards sit under their turn's last row: Otto's reply, not the folded work above it. A turn
  // with no row yet borrows the row above, so a card never goes missing.
  const cardsByRow = new Map<string, OttoTurn["cards"]>();
  const lastRow = lastRowOfTurns(bubbles, view.turns);
  let earlierRow: string | null = null;
  for (const turn of view.turns) {
    const row: string | null = lastRow.get(turn) ?? earlierRow;
    if (lastRow.has(turn)) earlierRow = row;
    if (row && turn.cards.length)
      cardsByRow.set(row, [...(cardsByRow.get(row) ?? []), ...turn.cards]);
  }

  const extras = new Map<string, ReactNode>();
  for (const bubble of bubbles) {
    if (bubble.kind !== "assistant") continue;
    const found = (bubble.itemIds ?? []).flatMap((id) => {
      const entry = view.extrasByItemId.get(id);
      return entry ? [entry] : [];
    });
    const cards = cardsByRow.get(bubble.stableId) ?? [];
    if (found.length === 0 && cards.length === 0) continue;
    extras.set(
      bubble.stableId,
      <div className="flex flex-col gap-2" data-testid="otto-row-extras">
        <OttoReceipts
          receipts={found.flatMap((entry) => entry.receipts)}
          onOpenThread={onOpenThread}
        />
        {cards.map(({ id, card }) => (
          <OttoCardView key={id} id={id} card={card} />
        ))}
        <OttoSuggestionControls
          sessionId={sessionId}
          suggestions={found.flatMap((entry) => entry.suggestions)}
        />
      </div>,
    );
  }
  return extras;
}

/**
 * Which streamed blocks Otto's chat leaves out: those of responses to input no person wrote,
 * known as they stream or from the saved items. What Otto told the person and approval
 * prompts still show.
 */
export function ottoHidesBlock(
  view: OttoTranscriptView,
  streamedAutomaticResponseIds: readonly string[],
): (block: AnyBlock) => boolean {
  const hidden = new Set([...streamedAutomaticResponseIds, ...view.backgroundResponseIds]);
  for (const responseId of view.personResponseIds) hidden.delete(responseId);
  return (block) => {
    if (block.type === "user_message") return automaticContentKind(block.content) !== null;
    if (block.type === "elicitation") return false;
    if (block.type === "text_done" && block.origin === TELL_ORIGIN) return false;
    return hidden.has(block.ctx.responseId);
  };
}

export function useOttoPresentation({
  items,
  greeting,
  onOpenThread,
  sessionId = null,
  working = false,
}: {
  items: ConversationItem[];
  /** Shown under Otto's avatar on an empty conversation. */
  greeting: ReactNode;
  onOpenThread: (counterpart: string) => void;
  /** Otto's session, where a suggestion's "Do it" sends the person's message. */
  sessionId?: string | null;
  /** Whether Otto is busy, which its avatar shows. */
  working?: boolean;
}): ChatPresentation {
  const view = useMemo(() => ottoTranscriptView(items), [items]);
  const streamedAutomatic = useConversationEntryValue(
    sessionId,
    (state) => state.automaticResponseIds,
  );
  const hidesBlock = useMemo(
    () => ottoHidesBlock(view, streamedAutomatic),
    [view, streamedAutomatic],
  );
  return useMemo<ChatPresentation>(
    () => ({
      header: (empty) => (
        <OttoChatHeader working={working}>{empty ? greeting : null}</OttoChatHeader>
      ),
      assistant: { name: "Otto", icon: <OttoIcon className="size-4" aria-hidden /> },
      hiddenItemIds: view.hiddenItemIds,
      hiddenCallIds: view.hiddenCallIds,
      hidesBlock,
      responseExtras: (bubbles) => ottoRowExtras(bubbles, view, onOpenThread, sessionId),
      permissionPicker: <OttoPermissionPicker />,
    }),
    [greeting, view, hidesBlock, onOpenThread, sessionId, working],
  );
}
