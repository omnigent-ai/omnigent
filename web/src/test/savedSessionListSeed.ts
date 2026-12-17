/** Save a viewer's session list as an earlier page load would have, for fallback tests. */
import { QueryClient } from "@tanstack/react-query";
import type { Conversation, SessionSortBy } from "@/hooks/useConversations";
import { saveSessionList } from "@/lib/savedSessionList";
import { sessionRowsPage, type ScopeCacheData } from "@/lib/sidebarData";

export function seedSavedSessionList(
  userId: string,
  rows: Conversation[],
  sortBy: SessionSortBy = "updated_at",
): void {
  const queryKey = [
    "conversations",
    "",
    false,
    null,
    "mine",
    ...(sortBy === "created_at" ? [sortBy] : []),
  ];
  const previousPage = new QueryClient();
  previousPage.setQueryData<ScopeCacheData>(queryKey, {
    pages: [sessionRowsPage(rows)],
    pageParams: [undefined],
    windowSize: rows.length,
  });
  saveSessionList(previousPage, queryKey, userId, sortBy)();
}
