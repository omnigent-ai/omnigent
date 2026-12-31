import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchConversationsPage } from "@/hooks/useConversations";
import { listProjectTickets, type FactoryStage, type Ticket } from "@/lib/factoryApi";
import { useSearchParams } from "@/lib/routing";
import {
  agentStopped,
  FAILURES_QUERY_OPTIONS,
  groupFailures,
  ticketFailures,
  withRecordedCauses,
} from "./failureItems";
import { FailureGroups } from "./FailureGroups";

const PAGE_SIZE = 100;
const MAX_TICKET_PAGES = 3;

async function fetchNewestTickets(projectId: string, signal: AbortSignal) {
  const tickets: Ticket[] = [];
  let after: string | null = null;
  for (let pageNumber = 0; pageNumber < MAX_TICKET_PAGES; pageNumber += 1) {
    // oxlint-disable-next-line no-await-in-loop -- Each page supplies the next cursor.
    const page = await listProjectTickets(projectId, { after, limit: PAGE_SIZE }, signal);
    tickets.push(...page.data);
    after = page.next_cursor;
    if (!after) break;
  }
  return { tickets, capped: Boolean(after) };
}

/** A ticket board's Failures view: its tickets that are stuck or wait on the viewer, by cause. */
export function TicketFailures({
  projectId,
  projectName,
  owner,
  viewerId,
  stages,
  overlayClearance,
}: {
  projectId: string;
  projectName: string;
  owner: boolean;
  viewerId: string | null;
  stages: readonly FactoryStage[];
  overlayClearance?: string;
}) {
  const [search] = useSearchParams();
  const queryClient = useQueryClient();
  const tickets = useQuery({
    queryKey: ["failures", "tickets", viewerId, projectId],
    queryFn: ({ signal }) => fetchNewestTickets(projectId, signal),
    ...FAILURES_QUERY_OPTIONS,
  });
  const items = ticketFailures(tickets.data?.tickets ?? [], {
    board: projectName,
    stages,
    search,
    viewerId,
    // A stall reading expires within a minute, so judge the board as of when it loaded.
    nowMs: tickets.dataUpdatedAt,
  });
  const sessions = useQuery({
    queryKey: ["failures", "board-sessions", viewerId, projectId],
    queryFn: ({ signal }) =>
      fetchConversationsPage({
        project: projectName,
        searchQuery: "",
        includeArchived: false,
        limit: PAGE_SIZE,
        queryClient,
        signal,
      }),
    // The server looks a project's name up among the viewer's own projects.
    enabled: owner && items.some(agentStopped),
    ...FAILURES_QUERY_OPTIONS,
  });
  return (
    <div
      className="min-h-0 flex-1 overflow-y-auto px-4 pb-4"
      style={{ paddingBottom: overlayClearance }}
    >
      <FailureGroups
        groups={groupFailures(withRecordedCauses(items, sessions.data?.data ?? []))}
        summary={`${items.length} ticket${items.length === 1 ? "" : "s"}`}
        reads={[
          { query: tickets, error: "Couldn't load this board's tickets." },
          { query: sessions, error: "Couldn't load why these agents stopped." },
        ]}
        notes={tickets.data?.capped ? ["Checked the newest 300 tickets."] : []}
        empty="Nothing on this board has failed or is stuck."
      />
    </div>
  );
}
