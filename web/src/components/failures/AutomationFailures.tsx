import { useState } from "react";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { fetchConversationsPage, type Conversation } from "@/hooks/useConversations";
import { useScheduledTasks } from "@/hooks/useScheduledTasks";
import { useViewerId } from "@/hooks/useViewerId";
import { listRecentFailedRuns } from "@/lib/scheduledTasksApi";
import { dedupeSessionRows } from "@/lib/sidebarData";
import { automationFailures, FAILURES_QUERY_OPTIONS, groupFailures } from "./failureItems";
import { FailureGroups } from "./FailureGroups";

const MAX_SESSION_PAGES = 3;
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
      limit: 100,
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

/** The Automations page's Failures tab: what broke in the user's automations, by cause. */
export function AutomationFailures() {
  const [days, setDays] = useState(1);
  const queryClient = useQueryClient();
  const viewerId = useViewerId();
  const tasks = useScheduledTasks({ poll: false });
  const runs = useQuery({
    queryKey: ["failures", "runs", viewerId, days],
    queryFn: () => listRecentFailedRuns(days),
    ...FAILURES_QUERY_OPTIONS,
  });
  const sessions = useQuery({
    queryKey: ["failures", "sessions", viewerId, days],
    queryFn: ({ signal }) => fetchRecentSessions(queryClient, days, signal),
    ...FAILURES_QUERY_OPTIONS,
  });
  const now = Date.now() / 1000;
  const items = automationFailures(
    runs.data?.runs ?? [],
    sessions.data?.rows ?? [],
    tasks.data ?? [],
    { since: now - days * SECONDS_PER_DAY, now },
  );
  // By link, as an automation that failed for two reasons has two items.
  const count = new Set(items.map((item) => item.href)).size;
  const notes = [
    runs.data?.truncated && "Showing the newest 500 failed runs.",
    sessions.data?.capped && "Checked your 300 most recent sessions.",
  ].filter((note) => typeof note === "string");
  return (
    <>
      <Tabs
        value={String(days)}
        onValueChange={(value) => setDays(Number(value))}
        componentId="failures.window"
        className="mb-4"
      >
        <TabsList variant="pill" aria-label="Failure time window" className="gap-1">
          <TabsTrigger value="1" aria-controls={undefined} className="h-7 mobile-touch-target px-3">
            24 hours
          </TabsTrigger>
          <TabsTrigger value="7" aria-controls={undefined} className="h-7 mobile-touch-target px-3">
            7 days
          </TabsTrigger>
        </TabsList>
      </Tabs>
      <FailureGroups
        groups={groupFailures(items)}
        summary={`${count} automation${count === 1 ? "" : "s"}`}
        reads={[
          { query: tasks, error: "Couldn't load your automations." },
          { query: runs, error: "Couldn't load failed runs." },
          { query: sessions, error: "Couldn't load your automations' sessions." },
        ]}
        notes={notes}
        empty={`No failures in the last ${days === 7 ? "7 days" : "24 hours"}.`}
      />
    </>
  );
}
