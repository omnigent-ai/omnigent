import type { Conversation } from "@/hooks/useConversations";
import {
  collectInterruptedRunItems,
  interruptedRunKey,
  type InterruptedRunItem,
} from "@/lib/inbox";
import { useMutedProjects } from "@/lib/sessionMute";
import { useInboxReadStateScope, useSeenInboxKeys } from "./useSeenAutomationFailures";

/** Interrupted runs in `rows`, with browser-local dismissal per interruption. */
export function useInterruptedRuns(rows: Conversation[]) {
  const { scope, persist } = useInboxReadStateScope();
  const { seen, markRead } = useSeenInboxKeys("interrupted-runs", scope, persist);
  // Muting hides a session's card, so a mute change must recollect.
  useMutedProjects();
  const items = collectInterruptedRunItems(rows, seen);
  return {
    items,
    /** Sessions with a listed interruption, whose unread cards it replaces. */
    sessionIds: new Set(items.map(({ row }) => row.id)),
    dismiss: (item: InterruptedRunItem) => markRead(interruptedRunKey(item)),
  };
}
