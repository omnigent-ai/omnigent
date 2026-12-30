import { useQueries, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  fetchConversationsPage,
  useAutomationsEnabled,
  useProjects,
  type Conversation,
} from "@/hooks/useConversations";
import { useScheduledTasks } from "@/hooks/useScheduledTasks";
import { useViewerId } from "@/hooks/useViewerId";
import { listProjectTickets } from "@/lib/factoryApi";
import { listRecentFailedRuns } from "@/lib/scheduledTasksApi";
import { dedupeSessionRows } from "@/lib/sidebarData";
import { useFactoryFeature } from "@/projectHome/useFactoryProject";
import {
  automationFailures,
  groupFailures,
  mergeTicketSessions,
  sessionFailures,
  ticketFailures,
  type FailureItem,
} from "./failureItems";

const PAGE_SIZE = 100;
const MAX_SESSION_PAGES = 3;
const MAX_BOARDS = 25;
// No polling: a page left open reads again when the user returns to it.
const QUERY_OPTIONS = { staleTime: 60_000, refetchOnWindowFocus: true };
const SECONDS_PER_DAY = 86_400;

/** The user's sessions active in the last *days*, from at most `MAX_SESSION_PAGES` pages. */
async function fetchRecentSessions(queryClient: QueryClient, days: number, signal: AbortSignal) {
  const since = Date.now() / 1000 - days * SECONDS_PER_DAY;
  const rows: Conversation[] = [];
  let after: string | undefined;
  for (let pageNumber = 0; pageNumber < MAX_SESSION_PAGES; pageNumber += 1) {
    // oxlint-disable-next-line no-await-in-loop -- Each page supplies the next cursor.
    const page = await fetchConversationsPage({
      after,
      searchQuery: "",
      includeArchived: false,
      visibility: "mine",
      limit: PAGE_SIZE,
      queryClient,
      signal,
    });
    rows.push(...page.data);
    // Older family members can follow the page's own rows, so prefer its boundary.
    const last = page.page_boundary ?? page.data.at(-1);
    if (!page.has_more || !page.last_id || (last && last.updated_at < since))
      return { rows: dedupeSessionRows(rows), capped: false };
    after = page.last_id;
  }
  return { rows: dedupeSessionRows(rows), capped: true };
}

/** What broke in the last *days*. Each source loads, and can fail, on its own. */
export function useFailures(days: number) {
  const queryClient = useQueryClient();
  const automationsEnabled = useAutomationsEnabled();
  const boardsEnabled = useFactoryFeature();
  const viewerId = useViewerId();
  const tasks = useScheduledTasks({ active: automationsEnabled });
  const runs = useQuery({
    queryKey: ["failures", "runs", viewerId, days],
    queryFn: () => listRecentFailedRuns(days),
    enabled: automationsEnabled,
    ...QUERY_OPTIONS,
  });
  const sessions = useQuery({
    queryKey: ["failures", "sessions", viewerId, days],
    queryFn: ({ signal }) => fetchRecentSessions(queryClient, days, signal),
    ...QUERY_OPTIONS,
  });
  const projects = useProjects({ enabled: boardsEnabled });
  const boardProjects = boardsEnabled
    ? (projects.data ?? []).filter((project) => project.factory_enabled)
    : [];
  const boards = useQueries({
    queries: boardProjects.slice(0, MAX_BOARDS).map((project) => ({
      queryKey: ["failures", "tickets", viewerId, project.id],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        listProjectTickets(project.id, { limit: PAGE_SIZE }, signal),
      ...QUERY_OPTIONS,
    })),
  });

  const now = Date.now() / 1000;
  const since = now - days * SECONDS_PER_DAY;
  const automations = automationsEnabled ? (tasks.data ?? []) : [];
  const failedRuns = runs.data?.runs ?? [];
  // A continued session outlives the run, so its own state still counts.
  const startsSessions = new Set(
    automations.filter((task) => task.sessionMode === "new").map((task) => task.id),
  );
  const sessionItems = sessionFailures(sessions.data?.rows ?? [], {
    since,
    now,
    covered: new Set(
      failedRuns
        .filter((run) => startsSessions.has(run.scheduledTaskId))
        .map((run) => run.conversationId),
    ),
  });
  // A stall reading expires within a minute, so judge each board as of when it loaded.
  const ticketItems = boards.flatMap(({ data, dataUpdatedAt }, index) =>
    data ? ticketFailures(boardProjects[index], data.data, viewerId, dataUpdatedAt) : [],
  );
  const items = [
    ...automationFailures(failedRuns, automations, since),
    ...mergeTicketSessions(sessionItems, ticketItems),
  ];
  // By link, as an automation that failed for two reasons has two items.
  const count = (source: FailureItem["source"]) =>
    new Set(items.filter((item) => item.source === source).map((item) => item.href)).size;

  const sources = [
    { label: "automations", queries: automationsEnabled ? [tasks, runs] : [] },
    { label: "sessions", queries: [sessions] },
    { label: "ticket boards", queries: boardsEnabled ? [projects, ...boards] : [] },
  ];
  return {
    groups: groupFailures(items),
    counts: {
      automation: count("automation"),
      session: count("session"),
      ticket: count("ticket"),
    },
    isLoading: sources.some(({ queries }) => queries.some((query) => query.isPending)),
    errors: sources.flatMap(({ label, queries }) => {
      const failed = queries.filter((query) => query.isError);
      const retry = () => failed.forEach((query) => void query.refetch());
      return failed.length > 0 ? [{ label, retry }] : [];
    }),
    /** Where the lists stop, so a short page isn't read as nothing having broken. */
    notes: [
      runs.data?.truncated && "Showing the newest 500 failed runs.",
      sessions.data?.capped && "Checked your 300 most recent sessions.",
      boardProjects.length > MAX_BOARDS && `Checked your first ${MAX_BOARDS} ticket boards.`,
      boards.some((board) => board.data?.next_cursor) &&
        "Checked only the newest 100 tickets on larger boards.",
    ].filter((note) => typeof note === "string"),
  };
}
