// A ticket's linked pull requests: each stays a link, and shows its live GitHub state
// and CI once the server reads them.

import {
  type InfiniteData,
  keepPreviousData,
  type QueryClient,
  useInfiniteQuery,
  useQuery,
} from "@tanstack/react-query";
import { ExternalLinkIcon, GitPullRequestIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketPullRequestStatuses,
  listTicketPullRequests,
  type Page,
  type TicketPullRequestStatus,
} from "@/lib/factoryApi";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { ApiError } from "@/lib/sessionsApi";
import { TicketPullRequestPills } from "./TicketPullRequestPills";

// A glance, not a feed: nothing polls it, and reopening within a minute reuses the last read.
const PULL_REQUEST_STATUS_STALE_MS = 60_000;
const PULL_REQUEST_PATH = /^\/(.+?)(?:\/-)?\/(?:pull|pull-requests|merge_requests)\/(\d+)(?:\/|$)/;
const NO_LINKS: Page<{ url: string }> = { data: [], next_cursor: null };

type Listing = InfiniteData<Page<{ url: string }>>;

/** A server without the listing (or a ticket that's gone) answers 404: show no section. */
function isMissing(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

/** Each listing page's cursor and links, which key that page's statuses. */
function listingPages(listing: Listing | undefined) {
  return (listing?.pages ?? []).map((page, index) => {
    const cursor = listing?.pageParams[index];
    return {
      after: typeof cursor === "string" ? cursor : null,
      urls: page.data.map(({ url }) => url),
    };
  });
}

function statusKey(projectId: string, ticketId: string, after: string | null, urls: string[]) {
  return [...factoryKeys.ticketPullRequestStatuses(projectId, ticketId), after, urls] as const;
}

/**
 * Reads a ticket's pull requests again, then the statuses of the pages it now shows. A page whose
 * links changed has a new key that reads by itself, so no status is read twice.
 */
export async function refreshTicketPullRequests(
  client: QueryClient,
  projectId: string,
  ticketId: string,
): Promise<void> {
  const listingKey = factoryKeys.ticketPullRequests(projectId, ticketId);
  await client.invalidateQueries({ queryKey: listingKey, exact: true });
  for (const { after, urls } of listingPages(client.getQueryData<Listing>(listingKey))) {
    void client.invalidateQueries(
      { queryKey: statusKey(projectId, ticketId, after, urls), exact: true },
      { cancelRefetch: false },
    );
  }
}

export function FactoryTicketPullRequests({
  projectId,
  ticketId,
}: {
  projectId: string;
  ticketId: string;
}) {
  const linked = useInfiniteQuery({
    queryKey: factoryKeys.ticketPullRequests(projectId, ticketId),
    queryFn: ({ pageParam }) =>
      listTicketPullRequests(projectId, ticketId, pageParam).catch((error: unknown) => {
        if (isMissing(error)) return NO_LINKS;
        throw error;
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  const pages = linked.data?.pages ?? [];
  // Newest first; a link repeated on an older page shows once. Only HTTP links render.
  const seen = new Set<string>();
  const shown = listingPages(linked.data).map((keys, index) => ({
    ...keys,
    links: pages[index].data.flatMap(({ url }) => {
      const parsed = parseHttpUrl(url);
      if (!parsed || seen.has(url)) return [];
      seen.add(url);
      return [{ url, parsed }];
    }),
  }));
  const linkCount = shown.reduce((count, page) => count + page.links.length, 0);
  // A failed refresh keeps the links already shown, like the linked sessions beside it.
  if (linked.isError && pages.length === 0) {
    return (
      <div role="alert" className="text-sm text-muted-foreground">
        Couldn’t load pull requests.
        <Button variant="ghost" size="xs" onClick={() => void linked.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  if (linkCount === 0 && !linked.hasNextPage) return null;
  return (
    <section aria-label="Pull requests" className="flex flex-col gap-1.5">
      <h3 className="text-sm font-medium text-muted-foreground">Pull requests</h3>
      {linkCount > 0 && (
        <ul className="divide-y divide-border/60 overflow-hidden rounded-lg border border-border/60">
          {shown.map((page) => (
            <PullRequestRows
              key={page.after ?? ""}
              projectId={projectId}
              ticketId={ticketId}
              {...page}
            />
          ))}
        </ul>
      )}
      {linked.isFetchNextPageError && (
        <div role="alert" className="text-sm text-muted-foreground">
          Couldn’t load older pull requests.
          <Button variant="ghost" size="xs" onClick={() => void linked.fetchNextPage()}>
            Try again
          </Button>
        </div>
      )}
      {linked.hasNextPage && !linked.isFetchNextPageError && (
        <Button
          variant="ghost"
          size="xs"
          className="self-start text-muted-foreground"
          disabled={linked.isFetchingNextPage}
          onClick={() => void linked.fetchNextPage()}
        >
          {linked.isFetchingNextPage ? "Loading…" : "Show older pull requests"}
        </Button>
      )}
    </section>
  );
}

/** One listing page's rows, with the statuses the server read for that page. */
function PullRequestRows({
  projectId,
  ticketId,
  after,
  urls,
  links,
}: {
  projectId: string;
  ticketId: string;
  after: string | null;
  urls: string[];
  links: { url: string; parsed: URL }[];
}) {
  const statuses = useQuery({
    // A newly linked pull request changes the page's links, which reads its status at once.
    queryKey: statusKey(projectId, ticketId, after, urls),
    queryFn: () => getTicketPullRequestStatuses(projectId, ticketId, after),
    enabled: links.length > 0,
    // Earlier statuses stay while it reads; a new link shows plain until its own arrives.
    placeholderData: keepPreviousData,
    staleTime: PULL_REQUEST_STATUS_STALE_MS,
    retry: false,
  });
  const byUrl = new Map((statuses.data?.data ?? []).map((status) => [status.url, status]));
  return links.map(({ url, parsed }) => (
    <li key={url}>
      <PullRequestLink url={url} parsed={parsed} status={byUrl.get(url)} />
    </li>
  ));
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
