import { useInfiniteQuery } from "@tanstack/react-query";
import { LinkIcon } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { copyText } from "@/lib/clipboard";
import { factoryKeys, listRelatedTickets, type FactoryStage } from "@/lib/factoryApi";
import { Link, useLocation, useRebasePath, useSearchParams } from "@/lib/routing";
import { getShareableAppLink } from "@/lib/shareLink";
import {
  PROJECT_ID_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
  projectTicketPanelSearch,
} from "./projectHomeNavigation";
import { FactoryTicketNumberLabel, factoryTicketNumberWithFallback } from "./FactoryTicketNumber";

export function FactoryRelatedTickets({
  projectId,
  ticketId,
  relatedIds,
  stages,
}: {
  projectId: string;
  ticketId: string;
  /** The ids the ticket lists as related; some may since have been deleted. */
  relatedIds: readonly string[];
  stages: readonly FactoryStage[];
}) {
  const [search] = useSearchParams();
  const related = useInfiniteQuery({
    // Keyed by the ids, so linking or unlinking one reads the list again.
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "related", ...relatedIds],
    queryFn: ({ pageParam }) => listRelatedTickets(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: relatedIds.length > 0,
  });
  if (relatedIds.length === 0) return null;
  const tickets = related.data?.pages.flatMap((page) => page.data) ?? [];
  if (related.isSuccess && tickets.length === 0 && !related.hasNextPage) return null;
  const stageName = (stageId: string) =>
    stages.find((stage) => stage.id === stageId)?.name ?? stageId;
  return (
    <section
      aria-label="Related tickets"
      className="flex flex-col gap-1.5 group-data-[columns=2]/ticket:gap-3"
    >
      <h3 className="text-sm font-medium text-muted-foreground group-data-[columns=2]/ticket:text-base group-data-[columns=2]/ticket:font-semibold group-data-[columns=2]/ticket:text-foreground">
        Related tickets
      </h3>
      <ul className="flex flex-col gap-1 text-sm group-data-[columns=2]/ticket:divide-y group-data-[columns=2]/ticket:gap-0 group-data-[columns=2]/ticket:rounded-lg group-data-[columns=2]/ticket:border">
        {tickets.map((ticket) => (
          <li key={ticket.id}>
            <Link
              to={projectTicketPanelSearch(ticket.id, search)}
              className="flex min-w-0 items-center gap-2 rounded-md py-0.5 underline-offset-2 hover:underline group-data-[columns=2]/ticket:p-3"
            >
              <FactoryTicketNumberLabel number={ticket.number} className="shrink-0" />
              <span
                className="min-w-0 flex-1 truncate group-data-[columns=2]/ticket:whitespace-normal"
                title={factoryTicketNumberWithFallback(ticket.number, ticket.title)}
              >
                {ticket.title}
              </span>
              <Badge variant="outline" className="shrink-0">
                {stageName(ticket.stage_id)}
              </Badge>
            </Link>
          </li>
        ))}
      </ul>
      {related.isError && (
        <div role="alert" className="text-sm text-muted-foreground">
          Couldn’t load related tickets.
          <Button
            variant="ghost"
            size="xs"
            onClick={() =>
              void (related.isFetchNextPageError ? related.fetchNextPage() : related.refetch())
            }
          >
            Try again
          </Button>
        </div>
      )}
      {related.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="self-start"
          disabled={related.isFetchingNextPage}
          onClick={() => void related.fetchNextPage()}
        >
          {related.isFetchingNextPage ? "Loading…" : "Load more related tickets"}
        </Button>
      )}
    </section>
  );
}

/** Copies the absolute link that opens this ticket on its project's board. */
export function CopyTicketLinkButton({ ticketId }: { ticketId: string }) {
  const { pathname, search } = useLocation();
  const rebasePath = useRebasePath();
  function copy() {
    const params = new URLSearchParams({ [PROJECT_PANEL_TICKET_PARAM]: ticketId });
    const projectId = new URLSearchParams(search).get(PROJECT_ID_PARAM);
    if (projectId !== null) params.set(PROJECT_ID_PARAM, projectId);
    const url = getShareableAppLink(pathname, rebasePath, params);
    void copyText(url).then(
      () => toast.success("Link copied"),
      () => toast.error("Couldn’t copy the link", { description: url }),
    );
  }
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon-sm"
      aria-label="Copy link to ticket"
      title="Copy link to ticket"
      className="shrink-0 text-muted-foreground"
      onClick={copy}
    >
      <LinkIcon />
    </Button>
  );
}
