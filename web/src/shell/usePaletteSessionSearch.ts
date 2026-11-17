// ⌘K's session data: recent sessions, archived included, while the query is
// empty, then grouped server-side title and content search. Rendering stays in the palette.

import { defaultFilter } from "cmdk";
import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  type Conversation,
  type ConversationsPage,
  type ProjectSummary,
  useProjects,
  isAbortTimeout,
  useConversations,
  useSessionSearch,
} from "@/hooks/useConversations";
import { rememberOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { useLoadedConversationsSelector } from "@/hooks/useSidebarData";
import { sessionRowsPage } from "@/lib/sidebarData";
import { BOOT_PROBE_TIMEOUT_MS } from "@/lib/bootCapabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { MatchRange } from "@/components/ui/quick-pick";
import { isBareNumber, isPullRequestLookup, matchSessions } from "./sessionMatching";
import { conversationDisplayLabel, getConversationAgentType } from "./sidebarNav";

/** Debounce matches the sidebar search (300ms) so keystrokes don't each fetch. */
const SEARCH_DEBOUNCE_MS = 300;
/** How many recent sessions to show before the user types, so the Actions
    group stays visible without scrolling. Typing lifts the cap. */
const IDLE_SESSION_LIMIT = 5;
const SESSION_SEARCH_PAGE_BATCH = 10;
const SESSION_SEARCH_RESULT_LIMIT = 50;
/** Rows per page of each search group; "Show more" loads the next page. */
const SEARCH_GROUP_PAGE_SIZE = 8;
const EMPTY_PROJECTS: readonly ProjectSummary[] = [];
const EMPTY_PAGES: readonly ConversationsPage[] = [];

export const PULL_REQUEST_NOT_FOUND = "No matching pull request in the loaded sessions.";

export interface PaletteSession {
  id: string;
  label: string;
  agent: string;
  archived: boolean;
  snippet: string | null;
  parent: string | null;
  project: string | null;
  /** The session's list row, which its actions read their facts from. */
  conversation: Conversation;
  /** Where the session matcher hit the label; absent for server matches it didn't rank. */
  labelRanges?: readonly MatchRange[];
}

/** Flatten list pages into palette rows, dropping repeated ids and, unless
    `includeArchived`, archived sessions. `newestFirst` re-sorts the rows by
    `updated_at`, because pushed updates reorder sessions without a refetch. */
function paletteSessions(
  pages: readonly ConversationsPage[],
  options: Parameters<typeof paletteRows>[1],
): PaletteSession[] {
  return paletteRows(
    pages.flatMap((page) => page.data),
    options,
  );
}

/** `rows` with each session once, keeping its first copy. */
function uniqueRows(rows: readonly Conversation[]): Conversation[] {
  const seen = new Set<string>();
  return rows.filter((row) => {
    if (seen.has(row.id)) return false;
    seen.add(row.id);
    return true;
  });
}

/** Palette rows for `rows`, in order unless `newestFirst`; see `paletteSessions`. */
function paletteRows(
  rows: Conversation[],
  {
    includeArchived = false,
    excludeIds = new Set(),
    newestFirst = false,
    projectNamesById,
    parentTitles,
  }: {
    includeArchived?: boolean;
    excludeIds?: ReadonlySet<string>;
    newestFirst?: boolean;
    projectNamesById: ReadonlyMap<string, string>;
    parentTitles?: ReadonlyMap<string, string | null>;
  },
): PaletteSession[] {
  const seen = new Set(excludeIds);
  const out: PaletteSession[] = [];
  // Stable, so rows with the same timestamp keep the server's order.
  if (newestFirst) rows.sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
  for (const c of rows) {
    if ((c.archived && !includeArchived) || seen.has(c.id)) continue;
    seen.add(c.id);
    out.push({
      id: c.id,
      label: conversationDisplayLabel(c),
      agent: getConversationAgentType(c),
      archived: c.archived === true,
      // Present only when the match was in chat content (not the title);
      // the server omits it otherwise. Shown as a dimmed second line.
      snippet: c.search_snippet ?? null,
      parent:
        c.family?.representative_id && c.family.representative_id !== c.id
          ? (c.family.representative_title ??
            parentTitles?.get(c.family.representative_id) ??
            "Session group")
          : null,
      project: (c.project_id != null ? projectNamesById.get(c.project_id) : undefined) ?? null,
      conversation: c,
    });
  }
  return out;
}

export function usePaletteSessionSearch({
  open,
  sessionsOnly,
  matchLoaded = false,
  includeArchived,
}: {
  open: boolean;
  sessionsOnly: boolean;
  /**
   * Whether a session picker lists archived sessions, for an action that applies to them such
   * as Unarchive. Unset, ⌘K's recent list includes them and Find a session doesn't.
   */
  includeArchived?: boolean;
  /**
   * Fuzzy-match loaded sessions as the user types. Both palettes match PR numbers immediately.
   */
  matchLoaded?: boolean;
}) {
  const { data: projects = EMPTY_PROJECTS } = useProjects({ enabled: open });
  // The switcher can match several pages on each keystroke. Keep the first name per id.
  const projectNamesById = useMemo(() => {
    const names = new Map<string, string>();
    for (const { id, name } of projects) {
      if (id !== null && !names.has(id)) names.set(id, name);
    }
    return names;
  }, [projects]);
  // The sidebar's loaded rows, read only while open, so other sessions' row updates
  // (a background turn edge) skip the closed palette.
  const sidebarRows = useLoadedConversationsSelector((loaded) => (open ? loaded.rows : undefined));
  const [query, setQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [pageLimit, setPageLimit] = useState(SESSION_SEARCH_PAGE_BATCH);

  // Reset the query when the palette closes so it reopens clean.
  useEffect(() => {
    if (!open) {
      setQuery("");
      setDebouncedQuery("");
      setPageLimit(SESSION_SEARCH_PAGE_BATCH);
    }
  }, [open]);
  // The QuickPick palette resets again in the render that opens it, so one reopened while the
  // last close is still settling never shows that query, and keys typed at once don't add to it.
  const [renderedOpen, setRenderedOpen] = useState(open);
  if (renderedOpen !== open) {
    setRenderedOpen(open);
    if (open && matchLoaded) {
      setQuery("");
      setDebouncedQuery("");
      setPageLimit(SESSION_SEARCH_PAGE_BATCH);
    }
  }

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQuery(query), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query]);

  // ⌘K's recent list includes archived sessions, so one archived by mistake stays
  // a keystroke away; Find a session filters active ones by name.
  const recentIncludesArchived = includeArchived ?? !sessionsOnly;
  const { data, isFetching, isError, refetch, hasNextPage, fetchNextPage, isFetchNextPageError } =
    useConversations("", recentIncludesArchived, { enabled: open });
  // The sidebar's loaded sessions fill the recent rows until that list loads.
  const sidebarPages = useMemo(
    () => (sidebarRows ? [sessionRowsPage([...sidebarRows])] : undefined),
    [sidebarRows],
  );
  const recentPages = data?.pages ?? (sessionsOnly ? undefined : sidebarPages) ?? EMPTY_PAGES;
  const serverInfo = useServerInfo();
  // Older servers ignore `search_scope`, so they get one mixed group instead.
  const groupedSearch = serverInfo !== "loading" && serverInfo.session_search_scope === true;
  // Servers without stored PRs can still find literal references in titles or messages.
  const hasPullRequests = serverInfo === "loading" || serverInfo.session_pull_requests === true;
  const lookupOnly = (value: string) => hasPullRequests && isPullRequestLookup(value);
  const pullRequestLookup = lookupOnly(query);
  const bareNumber = hasPullRequests && isBareNumber(query);
  const matchPullRequests = pullRequestLookup || bareNumber;
  const searching =
    !sessionsOnly && debouncedQuery !== "" && !pullRequestLookup && !lookupOnly(debouncedQuery);
  // Loaded sessions match at once, without waiting for the debounce or the server.
  const matchingLoaded = matchPullRequests || (matchLoaded && query.trim() !== "");
  // Server matches answer the debounced query. Next to loaded matches, which follow every
  // keystroke, they show only once it has caught up, and never for a cleared query.
  const showingServerMatches =
    searching && ((!matchLoaded && !bareNumber) || debouncedQuery === query);
  // Wait briefly for server info so a supporting server never gets the mixed
  // request; if it stalls, fall back to that request rather than never searching.
  const serverInfoLoading = serverInfo === "loading";
  const [serverInfoWaitExpired, setServerInfoWaitExpired] = useState(false);
  useEffect(() => {
    if (!serverInfoLoading || !searching || serverInfoWaitExpired) return;
    const timer = setTimeout(() => setServerInfoWaitExpired(true), BOOT_PROBE_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [serverInfoLoading, searching, serverInfoWaitExpired]);
  const awaitingServerInfo = serverInfoLoading && !serverInfoWaitExpired;
  // A session picker's policy holds for the server's matches too; ⌘K's root search keeps archived.
  const searchIncludesArchived = includeArchived ?? true;
  const searchOptions = {
    enabled: open && searching && !awaitingServerInfo,
    limit: SEARCH_GROUP_PAGE_SIZE,
    includeArchived: searchIncludesArchived,
  };
  const titleSearch = useSessionSearch(
    debouncedQuery,
    groupedSearch ? "title" : "all",
    searchOptions,
  );
  const contentSearch = useSessionSearch(debouncedQuery, "content", {
    ...searchOptions,
    enabled: searchOptions.enabled && groupedSearch,
  });
  const loadedPages = data?.pages.length ?? 0;
  useEffect(() => {
    if (
      open &&
      sessionsOnly &&
      hasNextPage &&
      loadedPages < pageLimit &&
      !isFetching &&
      !isError &&
      !isFetchNextPageError
    ) {
      void fetchNextPage();
    }
  }, [
    open,
    sessionsOnly,
    hasNextPage,
    loadedPages,
    pageLimit,
    isFetching,
    isError,
    isFetchNextPageError,
    fetchNextPage,
  ]);

  const parentTitles = useMemo(
    () =>
      new Map(
        [recentPages, titleSearch.data?.pages ?? [], contentSearch.data?.pages ?? []]
          .flat()
          .flatMap((page) => page.data)
          .map((row) => [row.id, row.title]),
      ),
    [recentPages, titleSearch.data, contentSearch.data],
  );
  // The excerpt the server's message search found for each session. Its matches never match by
  // title, so a loaded session listed by a looser name match keeps the excerpt as its second line.
  const messageSnippets = useMemo(() => {
    const snippets = new Map<string, string>();
    if (!showingServerMatches) return snippets;
    for (const row of (contentSearch.data?.pages ?? []).flatMap((page) => page.data)) {
      if (row.search_snippet) snippets.set(row.id, row.search_snippet);
    }
    return snippets;
  }, [contentSearch.data, showingServerMatches]);
  const sessions = useMemo(() => {
    const serverMatches = showingServerMatches
      ? paletteSessions(titleSearch.data?.pages ?? [], {
          includeArchived: searchIncludesArchived,
          projectNamesById,
          parentTitles,
        })
      : [];
    if (matchingLoaded) {
      // The sidebar's pinned, folder and scoped rows too, which this list's window can miss.
      // Its lists are active-only, so a row archived after it loaded is left out; the recent
      // list and the server follow the search's archived policy.
      const loaded = uniqueRows([
        ...recentPages.flatMap((page) => page.data),
        ...(sidebarRows ?? []).filter((row) => !row.archived),
      ]).filter((row) => recentIncludesArchived || !row.archived);
      // Text searches page on the server. Link-only searches and the switcher have
      // their own display limit below.
      const allMatches = matchSessions(loaded, query);
      const loadedMatches =
        sessionsOnly || pullRequestLookup
          ? allMatches
          : allMatches.slice(0, SEARCH_GROUP_PAGE_SIZE);
      // The server's first page ranks with them by match quality, so an unloaded title match isn't
      // listed after looser ones; later pages follow in the server's order, below the rows shown.
      const firstTitlePage = showingServerMatches ? (titleSearch.data?.pages[0]?.data ?? []) : [];
      const matches =
        firstTitlePage.length > 0
          ? matchSessions(
              uniqueRows([...loadedMatches.map((match) => match.session), ...firstTitlePage]),
              query,
            )
          : loadedMatches;
      const matchesById = new Map(matches.map((match) => [match.session.id, match]));
      const local = paletteRows(
        matches.map((match) => match.session),
        { includeArchived: searchIncludesArchived, projectNamesById, parentTitles },
      ).map((session) => {
        const match = matchesById.get(session.id);
        return {
          ...session,
          labelRanges: match?.labelRanges,
          snippet:
            match?.pullRequestLabel ?? session.snippet ?? messageSnippets.get(session.id) ?? null,
        };
      });
      const listed = new Set(local.map((session) => session.id));
      return [...local, ...serverMatches.filter((session) => !listed.has(session.id))];
    }
    if (showingServerMatches) return serverMatches;
    // Archiving patches cached rows in place, so the active-only rows drop them here.
    const out = paletteSessions(recentPages, {
      includeArchived: recentIncludesArchived,
      newestFirst: true,
      projectNamesById,
      parentTitles,
    });
    if (sessionsOnly) {
      if (!query.trim()) return out;
      return out
        .map((session) => ({ ...session, score: defaultFilter(session.label, query.trim()) }))
        .filter((session) => session.score > 0)
        .sort((first, second) => second.score - first.score);
    }
    // The full first page would push Actions below the fold.
    return out.slice(0, IDLE_SESSION_LIMIT);
  }, [
    recentPages,
    recentIncludesArchived,
    sidebarRows,
    titleSearch.data,
    query,
    showingServerMatches,
    matchingLoaded,
    pullRequestLookup,
    sessionsOnly,
    searchIncludesArchived,
    projectNamesById,
    parentTitles,
    messageSnippets,
  ]);
  // Excludes title matches again in case a rename moved a session between the
  // two groups' requests: list rows need unique ids.
  const contentSessions = useMemo(
    () =>
      showingServerMatches
        ? paletteSessions(contentSearch.data?.pages ?? [], {
            includeArchived: searchIncludesArchived,
            projectNamesById,
            parentTitles,
            excludeIds: new Set(sessions.map((s) => s.id)),
          })
        : [],
    [
      contentSearch.data,
      showingServerMatches,
      searchIncludesArchived,
      sessions,
      projectNamesById,
      parentTitles,
    ],
  );
  const visibleSessions =
    sessionsOnly || pullRequestLookup ? sessions.slice(0, SESSION_SEARCH_RESULT_LIMIT) : sessions;
  const searchGroups = [titleSearch, contentSearch];
  const listError = (!searching || bareNumber) && (isError || isFetchNextPageError);
  const loadError =
    (sessionsOnly || query === debouncedQuery) &&
    (listError || (searching && searchGroups.some((group) => group.isError)));
  const searchTimedOut = searchGroups.some((group) => isAbortTimeout(group.error));
  const loadMoreError =
    (listError && isFetchNextPageError) ||
    (searching && searchGroups.some((group) => group.isFetchNextPageError));
  const searchFetching =
    (searching && awaitingServerInfo) || searchGroups.some((group) => group.isFetching);
  const retrying =
    searching && !listError
      ? searchGroups.some((group) => group.isError && group.isFetching)
      : isFetching;
  const retryLoad = (): void => {
    if (!searching || listError) {
      void (isFetchNextPageError ? fetchNextPage() : refetch());
      return;
    }
    for (const group of searchGroups) {
      if (group.isFetchNextPageError) void group.fetchNextPage();
      else if (group.isError) void group.refetch();
    }
  };

  const queryClient = useQueryClient();
  // Search results and ⌘K's archived-inclusive recent list are dropped once unobserved;
  // the sidebar lists the opened session from this copy, which keeps its owner.
  const rememberSearchRow = (id: string): void => {
    const paletteOwnedPages = recentIncludesArchived ? (data?.pages ?? []) : [];
    const searchRow = [titleSearch.data, contentSearch.data]
      .flatMap((results) => results?.pages ?? [])
      .concat(paletteOwnedPages)
      .flatMap((page) => page.data)
      .find((row) => row.id === id);
    if (searchRow) rememberOpenSessionRow(queryClient, searchRow);
  };

  return {
    placeholder: sessionsOnly
      ? "Search by session name or PR number…"
      : "Search sessions, PR numbers, or commands",
    query,
    setQuery,
    debouncedQuery,
    searching,
    /** Whether the server's matches answer the query shown, so they and their paging list. */
    showingServerMatches,
    sessions,
    visibleSessions,
    contentSessions,
    titleSearch,
    contentSearch,
    isFetching,
    loadingSessions: (sessionsOnly || matchPullRequests) && isFetching,
    loadError,
    loadMoreError,
    searchTimedOut,
    searchFetching,
    retrying,
    retryLoad,
    // Outside the switcher, only an explicit click loads another page of PR links.
    olderSessionsAvailable:
      hasNextPage === true && (sessionsOnly ? loadedPages >= pageLimit : matchPullRequests),
    searchOlderSessions: (): void => {
      if (sessionsOnly) setPageLimit(loadedPages + SESSION_SEARCH_PAGE_BATCH);
      else void fetchNextPage();
    },
    rememberSearchRow,
    /** The query names a linked pull request explicitly. */
    pullRequestLookup,
  };
}
