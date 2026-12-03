// A ticket's linked pull requests: each stays a link, and shows its live GitHub state
// and CI once the server reads them.

import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { ExternalLinkIcon, GitPullRequestIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketPullRequestStatuses,
  listTicketPullRequests,
  type TicketPullRequestStatus,
} from "@/lib/factoryApi";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { ApiError } from "@/lib/sessionsApi";
import { TicketPullRequestPills } from "./TicketPullRequestPills";

// Live PR state is a glance, not a feed: refresh it at most once a minute.
const PULL_REQUEST_STATUS_STALE_MS = 60_000;
const PULL_REQUEST_PATH = /^\/(.+?)(?:\/-)?\/(?:pull|pull-requests|merge_requests)\/(\d+)(?:\/|$)/;

/** A server without the listing (or a ticket that's gone) answers 404: show no section. */
function isMissing(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export function FactoryTicketPullRequests({
  projectId,
  ticketId,
}: {
  projectId: string;
  ticketId: string;
}) {
  const listKey = [...factoryKeys.ticket(projectId, ticketId), "pull-requests"] as const;
  const linked = useQuery({
    queryKey: listKey,
    queryFn: () =>
      listTicketPullRequests(projectId, ticketId).catch((error: unknown) => {
        if (isMissing(error)) return null;
        throw error;
      }),
  });
  // Only HTTP links render; the server stores no other kind.
  const pullRequests = (linked.data?.data ?? []).flatMap(({ url }) => {
    const parsed = parseHttpUrl(url);
    return parsed ? [{ url, parsed }] : [];
  });
  const statuses = useQuery({
    // A newly linked pull request reads its status at once, not when the last read goes stale.
    queryKey: [...listKey, "status", pullRequests.map(({ url }) => url)],
    queryFn: () => getTicketPullRequestStatuses(projectId, ticketId),
    enabled: pullRequests.length > 0,
    // Earlier statuses stay while it reads; the new link shows plain until its own arrives.
    placeholderData: keepPreviousData,
    staleTime: PULL_REQUEST_STATUS_STALE_MS,
    retry: false,
  });
  if (linked.isError) {
    return (
      <div role="alert" className="text-sm text-muted-foreground">
        Couldn’t load pull requests.
        <Button variant="ghost" size="xs" onClick={() => void linked.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  if (pullRequests.length === 0) return null;
  const byUrl = new Map((statuses.data?.data ?? []).map((status) => [status.url, status]));
  return (
    <section aria-label="Pull requests" className="flex flex-col gap-1.5">
      <h3 className="text-sm font-medium text-muted-foreground">Pull requests</h3>
      <ul className="divide-y divide-border/60 overflow-hidden rounded-lg border border-border/60">
        {pullRequests.map(({ url, parsed }) => (
          <li key={url}>
            <PullRequestLink url={url} parsed={parsed} status={byUrl.get(url)} />
          </li>
        ))}
      </ul>
      {linked.data?.has_more && (
        <p className="text-xs text-muted-foreground">
          Showing the latest {pullRequests.length} pull requests.
        </p>
      )}
    </section>
  );
}

function PullRequestLink({
  url,
  parsed,
  status,
}: {
  url: string;
  parsed: URL;
  status?: TicketPullRequestStatus;
}) {
  const path = PULL_REQUEST_PATH.exec(parsed.pathname);
  const label = path ? `${path[1]} #${path[2]}` : `${parsed.host}${parsed.pathname}`;
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      title={url}
      className="flex min-w-0 items-center gap-3 p-3 text-foreground transition-colors hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset"
    >
      <GitPullRequestIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium">{label}</span>
        {status ? (
          <span className="mt-1 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <TicketPullRequestPills status={status} />
          </span>
        ) : (
          // Loading, or GitHub won't show it: no state is claimed.
          <span className="block text-sm text-muted-foreground">Pull request on {parsed.host}</span>
        )}
      </span>
      <ExternalLinkIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
    </a>
  );
}
