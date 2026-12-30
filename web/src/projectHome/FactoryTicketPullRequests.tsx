// A ticket's linked pull requests: each stays a link, and shows its live provider state
// and CI once the server reads them.

import { useCallback, useId, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { GitPullRequestIcon } from "lucide-react";
import {
  type InfiniteData,
  keepPreviousData,
  infiniteQueryOptions,
  matchQuery,
  type QueryClient,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  getTicketPullRequestStatuses,
  listTicketPullRequests,
  type Page,
} from "@/lib/factoryApi";
import { parseHttpUrl } from "@/lib/openLinkInApp";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { TicketPullRequestLink } from "./TicketPullRequestLink";
import { FactoryTicketPullRequestInput } from "./FactoryTicketPullRequestInput";
import { useFactoryDraft } from "./factoryTicketDrafts";
import { ticketSectionMountOptions } from "./ticketSectionMountOptions";

// A glance, not a feed: nothing polls it, and reopening within a minute reuses the last read.
const PULL_REQUEST_STATUS_STALE_MS = 60_000;
const NO_LINKS: Page<{ url: string }> & { unavailable: true } = {
  data: [],
  next_cursor: null,
  unavailable: true,
};

type Listing = InfiniteData<Page<{ url: string }>>;

export interface LoadedTicketPullRequests {
  urls: readonly string[];
  complete: boolean;
}

/** The listing already loaded by the pull request section, without starting a request. */
export function useLoadedTicketPullRequests(
  projectId: string,
  ticketId: string,
): LoadedTicketPullRequests {
  const client = useQueryClient();
  const subscribe = useCallback(
    (onChange: () => void) =>
      client.getQueryCache().subscribe((event) => {
        // Observer setup can notify during render without changing the listing.
        if (event.type.startsWith("observer")) return;
        if (
          matchQuery(
            { queryKey: factoryKeys.ticketPullRequests(projectId, ticketId), exact: true },
            event.query,
          )
        )
          onChange();
      }),
    [client, projectId, ticketId],
  );
  const data = useSyncExternalStore(subscribe, () =>
    client.getQueryData<Listing>(factoryKeys.ticketPullRequests(projectId, ticketId)),
  );
  return useMemo(
    () => ({
      urls: data?.pages.flatMap((page) => page.data.map(({ url }) => url)) ?? [],
      complete: data?.pages.at(-1)?.next_cursor === null,
    }),
    [data],
  );
}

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

export function factoryTicketPullRequestsOptions(projectId: string, ticketId: string) {
  return infiniteQueryOptions({
    queryKey: factoryKeys.ticketPullRequests(projectId, ticketId),
    queryFn: ({ pageParam }) =>
      listTicketPullRequests(projectId, ticketId, pageParam).catch((error: unknown) => {
        if (isMissing(error)) return NO_LINKS;
        throw error;
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
}

export function FactoryTicketPullRequests({
  projectId,
  ticketId,
  attachment,
  openedAt,
}: {
  projectId: string;
  ticketId: string;
  openedAt?: number;
  attachment?: {
    pending: boolean;
    error?: unknown;
    failedUrl?: string;
    submit: (url: string) => Promise<boolean>;
  };
}) {
  const [pullRequestUrl, setPullRequestUrl] = useFactoryDraft(
    projectId,
    ticketId,
    "pullRequestUrl",
  );
  const [editing, setEditing] = useState(false);
  const formId = useId();
  const attachButton = useRef<HTMLButtonElement>(null);
  const linked = useInfiniteQuery({
    ...factoryTicketPullRequestsOptions(projectId, ticketId),
    ...ticketSectionMountOptions(openedAt),
  });
  const pages = linked.data?.pages ?? [];
  const canAttach =
    attachment !== undefined &&
    pages.length > 0 &&
    !pages.some((page) => "unavailable" in page && page.unavailable === true);
  const showForm = canAttach && (editing || pullRequestUrl.length > 0);
  async function attach(value: string) {
    if (!attachment) return;
    try {
      if (await attachment.submit(value)) {
        setEditing(false);
        if (
          document.activeElement === document.body ||
          document.getElementById(formId)?.contains(document.activeElement)
        ) {
          attachButton.current?.focus();
        }
      }
    } catch {
      // The mutation keeps the refusal for the URL form to display.
    }
  }
  function cancel() {
    setPullRequestUrl("");
    setEditing(false);
    attachButton.current?.focus();
  }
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
  if (linkCount === 0 && !linked.hasNextPage && !canAttach) return null;
  return (
    <section
      aria-label="Pull requests"
      className="flex flex-col gap-1.5 group-data-[columns=2]/ticket:gap-3"
    >
      <div className="flex min-w-0 items-center gap-2">
        <h3 className="min-w-0 flex-1 text-sm font-medium text-muted-foreground group-data-[columns=2]/ticket:text-base group-data-[columns=2]/ticket:font-semibold group-data-[columns=2]/ticket:text-foreground">
          Pull requests
        </h3>
        {canAttach && (
          <Button
            ref={attachButton}
            type="button"
            variant="ghost"
            size="xs"
            aria-expanded={showForm}
            aria-controls={showForm ? formId : undefined}
            onClick={() => {
              setEditing(true);
              requestAnimationFrame(() => document.getElementById(`${formId}-url`)?.focus());
            }}
          >
            <GitPullRequestIcon aria-hidden className="size-3.5" /> Attach PR
          </Button>
        )}
      </div>
      {showForm && (
        <FactoryTicketPullRequestInput
          id={formId}
          value={pullRequestUrl}
          onChange={setPullRequestUrl}
          pending={attachment?.pending}
          onAttach={(value) => void attach(value)}
          onCancel={cancel}
          error={attachment?.failedUrl === pullRequestUrl.trim() ? attachment.error : undefined}
        />
      )}
      {canAttach && linkCount === 0 && !showForm && (
        <p className="text-sm text-muted-foreground">No pull requests attached.</p>
      )}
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
  return links.map(({ url, parsed }) => {
    const status = byUrl.get(url);
    const retryable =
      status?.availability === "unavailable" &&
      ["rate_limited", "timeout", "provider_error"].includes(status.reason);
    return (
      <li key={url}>
        <TicketPullRequestLink
          url={url}
          parsed={parsed}
          status={status}
          statusReadComplete={
            statuses.isSuccess && !statuses.isFetching && !statuses.isPlaceholderData
          }
        />
        {retryable && (
          <Button
            variant="ghost"
            size="sm"
            disabled={statuses.isFetching}
            aria-label={`Retry status for ${url}`}
            onClick={() => void statuses.refetch()}
          >
            Retry status
          </Button>
        )}
      </li>
    );
  });
}
