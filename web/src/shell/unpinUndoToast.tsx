import type { QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import {
  PINNED_CONVERSATIONS_KEY,
  type Conversation,
  type PinnedConversationsResult,
} from "@/hooks/useConversations";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import { readPinnedConversationIds } from "./sidebarNav";

/** How long the post-unpin Undo pill stays up — long enough to catch a mis-click. */
const UNPIN_UNDO_DURATION_MS = 5000;

/** Numbers each pill's toast id, so a closing pill can't take a newer one with it. */
let pillCount = 0;

/** The pin toggle's `mutateAsync` (`useTogglePinnedConversation`). */
type WritePin = (vars: { id: string; pinned: boolean; pinnedAt?: number }) => Promise<unknown>;

/** Whether the session is pinned now, in the server pinned cache or legacy local pins. */
function isPinnedNow(queryClient: QueryClient, id: string, previousPersonalPin?: string): boolean {
  const pins = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
  return (
    (pins?.conversations.some(
      (c) =>
        c.id === id &&
        ((c.family?.pinned ?? true) ||
          (c.labels?.[PINNED_LABEL_KEY] !== undefined &&
            c.labels[PINNED_LABEL_KEY] !== previousPersonalPin)),
    ) ??
      false) ||
    readPinnedConversationIds().includes(id)
  );
}

/**
 * Unpin a session and, once the write lands, offer an Undo pill. Undo re-pins
 * at the previous pin value, so the session returns to its old Pinned slot (and
 * keeps its numeric jump shortcut); it does nothing if the session was pinned
 * again meanwhile, so it can't move that newer pin. A refused or failed unpin
 * rolls itself back and offers nothing. A newer unpin replaces the pill rather
 * than merging, since pin writes run one at a time. The pill closes on time even
 * while the pointer rests on it, and its close button dismisses it at once.
 *
 * @param queryClient - The app query client, to read the current pin state.
 * @param writePin - The pin toggle's `mutateAsync`.
 * @param id - The session to unpin.
 * @param before - The session's cached row before the unpin, if any.
 */
export function unpinWithUndo(
  queryClient: QueryClient,
  writePin: WritePin,
  id: string,
  before: Pick<Conversation, "title" | "labels" | "family"> | undefined,
): void {
  const previous = Number(before?.family?.pinned_at ?? before?.labels?.[PINNED_LABEL_KEY]);
  const pinnedAt = Number.isFinite(previous) && previous > 0 ? previous : undefined;
  writePin({ id, pinned: false })
    .then(() => {
      toast.dismiss(`unpin-undo-${pillCount}`);
      pillCount += 1;
      const toastId = `unpin-undo-${pillCount}`;
      toast("Unpinned session", {
        id: toastId,
        description: before?.title || undefined,
        duration: UNPIN_UNDO_DURATION_MS,
        action: {
          label: "Undo",
          onClick: () => {
            if (isPinnedNow(queryClient, id, before?.labels?.[PINNED_LABEL_KEY])) return;
            void writePin({ id, pinned: true, pinnedAt }).catch(() => {});
          },
        },
        closeButton: true,
        testId: "unpin-undo-toast-item",
      });
      // Sonner pauses its own countdown while the pointer rests on the pill.
      setTimeout(() => toast.dismiss(toastId), UNPIN_UNDO_DURATION_MS);
    })
    // The toggle's own onError already rolls the row back and reports it.
    .catch(() => {});
}
