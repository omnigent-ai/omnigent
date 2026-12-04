import { useMemo } from "react";

import type { ChildSessionInfo } from "@/hooks/useChildSessions";
import { type Conversation, useSessionSearch } from "@/hooks/useConversations";
import {
  useLoadedConversationsGetter,
  useLoadedConversationsSelector,
} from "@/hooks/useSidebarData";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  type MentionState,
  rankSessionMentions,
  type SessionMention,
} from "@/lib/composerMentions";
import { childPrimaryLabel } from "@/shell/subagentLabel";

/** Matches the command palette's search debounce. */
export const MENTION_SEARCH_DEBOUNCE_MS = 300;

const NO_SUBAGENTS: readonly ChildSessionInfo[] = [];

function subagentMention(child: ChildSessionInfo): SessionMention {
  return { id: child.id, title: childPrimaryLabel(child), isSubagent: true };
}

function topLevelSessions(
  rows: readonly Conversation[] | undefined,
  currentSessionId: string | null,
): SessionMention[] {
  return (rows ?? [])
    .filter(
      (row) =>
        row.id !== currentSessionId &&
        !row.provisional &&
        !row.archived &&
        !row.parent_session_id &&
        !isTempConvId(row.id),
    )
    .map((row) => ({ id: row.id, title: row.title || "Untitled session", isSubagent: false }));
}

/** Find a destination's loaded session or child without subscribing to sidebar updates. */
export function useFindSessionMention(
  currentSessionId: string | null,
  subagents: readonly ChildSessionInfo[] = NO_SUBAGENTS,
): (id: string) => SessionMention | undefined {
  const getLoaded = useLoadedConversationsGetter();
  return (id) => {
    if (id === currentSessionId) return undefined;
    const child = subagents.find((item) => item.id === id);
    return child
      ? subagentMention(child)
      : topLevelSessions(getLoaded().rows, currentSessionId).find((item) => item.id === id);
  };
}

/**
 * Session rows for the composer ``@`` menu: the current session's subagents,
 * then the sessions already loaded for the sidebar, then server title-search
 * hits for the typed text, uncapped. Only the search issues a request, and only once
 * ``debouncedQuery`` is non-empty; the other sources are cache reads.
 *
 * :param mention: Active ``@`` token, or ``null`` when the menu is closed.
 * :param debouncedQuery: ``mention.query`` after the search debounce.
 * :param currentSessionId: Session the composer sends to; excluded from rows.
 * :param subagents: Children of the current session, listed first.
 */
export function useSessionMentionEntries({
  mention,
  debouncedQuery,
  currentSessionId,
  subagents = NO_SUBAGENTS,
}: {
  mention: MentionState | null;
  debouncedQuery: string;
  currentSessionId: string | null;
  subagents?: readonly ChildSessionInfo[];
}): SessionMention[] {
  // Optional: surfaces rendered outside the app shell (stories, embeds) have no
  // sidebar data, and then the menu lists subagents and search hits only. Read
  // only while the menu is open, so other sessions' row updates skip the composer.
  const loadedSessions = useLoadedConversationsSelector((loaded) =>
    mention ? loaded.rows : undefined,
  );
  const search = useSessionSearch(debouncedQuery, "title", {
    enabled: mention != null && !debouncedQuery.includes("/"),
    includeArchived: false,
  });
  return useMemo(() => {
    if (!mention) return [];
    const candidates: SessionMention[] = [
      ...subagents.map(subagentMention),
      ...topLevelSessions(loadedSessions, currentSessionId),
      ...topLevelSessions(
        search.data?.pages.flatMap((page) => page.data),
        currentSessionId,
      ),
    ];
    // Uncapped: the menu shows every loaded session when the list is opened.
    return rankSessionMentions(candidates, mention.query, Number.POSITIVE_INFINITY);
  }, [mention, subagents, loadedSessions, search.data, currentSessionId]);
}
