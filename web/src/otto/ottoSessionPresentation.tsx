// How Otto's session looks in the normal session chat: named Otto, its background work left
// out, and its receipts and cards under the messages they belong to.
import { type ReactNode, useMemo } from "react";

import type { ChatPresentation } from "@/components/chat/assistantPresentation";
import { OttoIcon } from "@/components/icons/OttoIcon";
import type { ConversationItem } from "@/lib/conversationItems";
import type { Bubble } from "@/lib/renderItems";
import { OttoCardView, OttoReceipts } from "./OttoChatView";
import { type OttoTranscriptView, ottoTranscriptView } from "./ottoChat";
import { OttoSuggestionControls } from "./OttoSuggestionControls";

/** Each shown row's receipts, cards and suggestions, keyed by the row's stable id. */
export function ottoRowExtras(
  bubbles: Bubble[],
  view: OttoTranscriptView,
  onOpenThread?: (counterpart: string) => void,
  sessionId: string | null = null,
): Map<string, ReactNode> {
  const extras = new Map<string, ReactNode>();
  for (const bubble of bubbles) {
    if (bubble.kind !== "assistant") continue;
    const found = (bubble.itemIds ?? []).flatMap((id) => {
      const entry = view.extrasByItemId.get(id);
      return entry ? [entry] : [];
    });
    if (found.length === 0) continue;
    extras.set(
      bubble.stableId,
      <div className="flex flex-col gap-2" data-testid="otto-row-extras">
        <OttoReceipts
          receipts={found.flatMap((entry) => entry.receipts)}
          onOpenThread={onOpenThread}
        />
        {found
          .flatMap((entry) => entry.cards)
          .map(({ id, card }) => (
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

export function useOttoPresentation({
  items,
  greeting,
  onOpenThread,
  sessionId = null,
}: {
  items: ConversationItem[];
  /** Shown above an empty conversation. */
  greeting: ReactNode;
  onOpenThread: (counterpart: string) => void;
  /** Otto's session, where a suggestion's "Do it" sends the person's message. */
  sessionId?: string | null;
}): ChatPresentation {
  const view = useMemo(() => ottoTranscriptView(items), [items]);
  return useMemo<ChatPresentation>(
    () => ({
      header: (empty) => (empty ? greeting : null),
      assistant: { name: "Otto", icon: <OttoIcon className="size-4" aria-hidden /> },
      hiddenItemIds: view.hiddenItemIds,
      responseExtras: (bubbles) => ottoRowExtras(bubbles, view, onOpenThread, sessionId),
    }),
    [greeting, view, onOpenThread, sessionId],
  );
}
