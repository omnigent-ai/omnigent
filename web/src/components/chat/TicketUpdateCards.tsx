// Compact router snapshots, routed comments and review handoffs keep their original prompt behind
// System details.

import {
  type MouseEventHandler,
  type ReactNode,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { queryOptions, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ChevronRightIcon,
  CircleAlertIcon,
  ClipboardCheckIcon,
  MessageSquareIcon,
} from "lucide-react";
import { useSession } from "@/hooks/useSession";
import { useProjects } from "@/hooks/useConversations";
import { useViewerId } from "@/hooks/useViewerId";
import { factoryKeys, listSharedFactoryProjects, type FactorySettings } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { ApiError, fetchSessionItemsPage } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import {
  type TicketUpdateMessage,
  ticketEventRaisedAsk,
  ticketUpdateSnippet,
} from "@/lib/ticketUpdateMessage";
import { StageBadge } from "@/projectHome/FactoryStageAppearance";
import { FoldedTicketMarkdown } from "@/projectHome/FactoryTicketMarkdown";
import { askAudience } from "@/projectHome/factoryTicketDecision";
import { projectHomePath, projectTicketPanelSearch } from "@/projectHome/projectHomeNavigation";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";
import { factoryTicketQuery } from "@/projectHome/factoryTicketQuery";

// A missing timestamp is preferable to scanning an entire conversation for an old card.
const MAX_RECEIPT_PAGES = 5;

async function receiptTimestamp(
  sessionId: string,
  messageId: string,
  signal: AbortSignal,
  olderThan?: string,
  pagesLeft = MAX_RECEIPT_PAGES,
  cursors = new Set<string>(),
): Promise<number | null> {
  const page = await fetchSessionItemsPage(sessionId, { olderThan, signal });
  const item = page.items.find((entry) => entry.id === messageId);
  if (item) return item.created_at ?? null;
  const oldestId = page.items[0]?.id;
  if (!page.hasMore || !oldestId || cursors.has(oldestId) || pagesLeft <= 1) return null;
  cursors.add(oldestId);
  return receiptTimestamp(sessionId, messageId, signal, oldestId, pagesLeft - 1, cursors);
}

async function sharedProjectName(
  projectId: string,
  after: string | null = null,
  cursors = new Set<string>(),
): Promise<string | null> {
  const page = await listSharedFactoryProjects(after);
  const project = page.data.find((entry) => entry.id === projectId);
  if (project) return project.name;
  if (page.next_cursor === null) return null;
  if (cursors.has(page.next_cursor)) throw new Error("Shared project paging did not advance");
  cursors.add(page.next_cursor);
  return sharedProjectName(projectId, page.next_cursor, cursors);
}

function useTicketUpdateProject(sessionId: string | null) {
  const featureOn = useFactoryFeature();
  const { session, isLoading: sessionLoading } = useSession(featureOn ? sessionId : null);
  const projectId =
    featureOn && session?.labels?.["omnigent.project_identity_id"] ? session.projectId : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    retry: false,
  });
  const projectsEnabled = Boolean(projectId) && settings.data?.enabled === true;
  const projects = useProjects({ enabled: projectsEnabled });
  const ownName = projects.data?.find((entry) => entry.id === projectId)?.name;
  const sharedEnabled = projectsEnabled && projects.isSuccess && !ownName;
  const shared = useQuery({
    queryKey: ["factory", projectId, "ticket-update-project-name"],
    queryFn: () => sharedProjectName(projectId!),
    enabled: sharedEnabled,
    staleTime: 30_000,
    retry: false,
  });
  const projectName = ownName ?? (!shared.isError ? shared.data : null);
  return {
    loading:
      featureOn &&
      (sessionLoading ||
        (Boolean(projectId) && settings.isLoading) ||
        (projectsEnabled && projects.isLoading) ||
        (sharedEnabled && shared.isLoading)),
    project:
      projectId && projectName && !settings.isError && settings.data?.enabled === true
        ? { projectId, projectName, settings: settings.data }
        : null,
  };
}

export function TicketUpdatePreview({
  sessionId,
  messageId,
  fallback,
  deliveryState,
  onClick,
  ...props
}: {
  sessionId: string | null;
  messageId: string;
  author: string | undefined;
  fallback: ReactNode;
  message: TicketUpdateMessage;
  systemText: string;
  createdAtS: number | undefined;
  pending?: boolean;
  deliveryState?: ReactNode;
  onClick?: MouseEventHandler<HTMLDivElement>;
}) {
  const { project, loading } = useTicketUpdateProject(sessionId);
  const loadingLabel =
    props.message.comment || props.message.review ? "Loading ticket" : "Loading ticket activity";
  if (loading)
    return (
      <div data-message-id={messageId} className="group w-full" onClick={onClick}>
        <div className="w-full rounded-xl border text-sm text-muted-foreground">
          <p role="status" aria-label={loadingLabel} className="px-3.5 py-2">
            {loadingLabel}…
          </p>
          <TicketUpdateDetails
            systemText={props.systemText}
            author={props.author}
            createdAtS={props.createdAtS}
          />
        </div>
        {deliveryState && <div className="flex max-w-full flex-col items-end">{deliveryState}</div>}
      </div>
    );
  return project ? (
    <div data-message-id={messageId} className="group w-full" onClick={onClick}>
      <TicketUpdateCards {...props} sessionId={sessionId} messageId={messageId} project={project} />
      {deliveryState && <div className="flex max-w-full flex-col items-end">{deliveryState}</div>}
    </div>
  ) : (
    fallback
  );
}

export function TicketUpdateCards({
  message,
  systemText,
  project,
  createdAtS,
  author,
  sessionId,
  messageId,
  pending = false,
}: {
  message: TicketUpdateMessage;
  systemText: string;
  project: { projectId: string; projectName: string; settings: FactorySettings };
  createdAtS: number | undefined;
  author: string | undefined;
  sessionId: string | null;
  messageId: string;
  pending?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const activityId = useId();
  const disclosureRef = useRef<HTMLButtonElement>(null);
  const activityRef = useRef<HTMLDivElement>(null);
  const viewer = useViewerId();
  const client = useQueryClient();
  const receipt = useQuery({
    queryKey: ["session", sessionId, "ticket-update-time", messageId],
    queryFn: ({ signal }) => receiptTimestamp(sessionId!, messageId, signal),
    enabled:
      !pending &&
      Boolean(sessionId) &&
      createdAtS === undefined &&
      message.events.some((event) => event.kind === "ask" || event.payload.ask === true),
    staleTime: Infinity,
    retry: false,
  });
  const receivedAt = createdAtS ?? (!receipt.isError ? receipt.data : null);
  const tickets = useQueries({
    queries: message.ticketIds.map((ticketId) =>
      queryOptions({
        ...factoryTicketQuery(client, project.projectId, ticketId),
        staleTime: 30_000,
        refetchInterval: (query): number | false => {
          const hasAsk = message.events.some(
            (event) =>
              event.ticketId === ticketId && (event.kind === "ask" || event.payload.ask === true),
          );
          if (!hasAsk) return false;
          const ask = query.state.data?.ask;
          // Keep retrying an unread ticket or a live ask after a transient read failure.
          if (
            query.state.data === undefined ||
            (!ask && receivedAt != null && query.state.dataUpdatedAt < receivedAt * 1000)
          )
            return 30_000;
          return ask &&
            typeof ask.raised_at === "number" &&
            receivedAt != null &&
            ask.raised_at <= receivedAt
            ? 30_000
            : false;
        },
        retry: false,
      }),
    ),
  });
  const rows = message.ticketIds.map((ticketId, index) => {
    const query = tickets[index];
    const accessLost =
      query?.error instanceof ApiError && [401, 403, 404].includes(query.error.status);
    const ticket = accessLost ? undefined : query?.data;
    const events = message.events.filter((event) => event.ticketId === ticketId);
    const ask = ticket?.ask;
    const currentAsk =
      !tickets[index]?.isError &&
      ask &&
      askAudience(ask, viewer).kind === "you" &&
      typeof ask.raised_at === "number" &&
      receivedAt != null &&
      ask.raised_at <= receivedAt &&
      events.some((event) => ticketEventRaisedAsk(event, ask))
        ? (ask.question ?? "A decision is waiting on you.")
        : null;
    const stage = project.settings.stages.stages.find((entry) => entry.id === ticket?.stage_id);
    const latest = events.at(-1)!;
    return { ticketId, ticket, stage, currentAsk, snippet: ticketUpdateSnippet(latest) };
  });
  const visibleRows = rows.filter((row) => expanded || row.currentAsk);
  const attention = rows.some((row) => Boolean(row.currentAsk));
  const activityHidden = visibleRows.length === 0;
  useLayoutEffect(() => {
    if (activityHidden && activityRef.current?.contains(document.activeElement)) {
      disclosureRef.current?.focus();
    }
  }, [activityHidden]);
  const ticketLink = (ticketId: string) =>
    `${projectHomePath(project.projectName)}${projectTicketPanelSearch(
      ticketId,
      new URLSearchParams({ projectId: project.projectId }),
    )}`;
  const { comment, review } = message;
  if (comment || review) {
    const [row] = rows;
    // The card records the message, so it names the ticket as the message did.
    const title = (comment ?? review)!.title;
    // An unreadable ticket still shows the stage the handoff named, plainly once no stage has
    // that name any more.
    const stage =
      row?.stage ??
      (review &&
        (project.settings.stages.stages.find((entry) => entry.name === review.stage) ?? {
          id: "",
          name: review.stage,
          color: "gray",
        }));
    return (
      <section
        aria-label={comment ? "Ticket comment" : "Ticket ready for review"}
        className="w-full overflow-hidden rounded-xl border bg-background text-sm shadow-xs"
      >
        <p className="flex min-w-0 items-center gap-1.5 px-3.5 py-2 text-muted-foreground">
          {comment ? (
            <>
              <MessageSquareIcon aria-hidden className="size-3.5 shrink-0" />
              <span className="min-w-0 truncate" title={`${comment.author} commented`}>
                <span className="font-medium text-foreground">{comment.author}</span> commented
              </span>
            </>
          ) : (
            <>
              <ClipboardCheckIcon aria-hidden className="size-3.5 shrink-0" />
              <span className="min-w-0 truncate">Ready for review</span>
            </>
          )}
        </p>
        {row && (
          <div className="flex min-w-0 flex-col gap-1 border-t px-3.5 py-2">
            <Link
              to={ticketLink(row.ticketId)}
              aria-label={`Open ticket: ${title}`}
              className="group/title flex min-w-0 items-center gap-2.5"
            >
              {stage && <StageBadge stage={stage} className="h-[18px] px-1.5 text-xs" />}
              <span
                className="min-w-0 flex-1 truncate font-medium group-hover/title:underline"
                title={title}
              >
                {title}
              </span>
            </Link>
            {comment && (
              <div className="text-muted-foreground">
                <FoldedTicketMarkdown
                  sessionId={sessionId}
                  projectId={project.projectId}
                  className="text-[13px]"
                >
                  {row.snippet}
                </FoldedTicketMarkdown>
              </div>
            )}
          </div>
        )}
        <TicketUpdateDetails systemText={systemText} author={author} createdAtS={createdAtS} />
      </section>
    );
  }
  return (
    <section
      aria-label="Ticket activity"
      className="flex w-full max-w-[640px] flex-col gap-2 text-sm"
    >
      <button
        ref={disclosureRef}
        type="button"
        aria-expanded={expanded}
        aria-controls={activityId}
        onClick={() => setExpanded(!expanded)}
        className="flex w-fit items-center gap-1.5 rounded-md px-2 py-1 text-left text-xs text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
      >
        <ChevronRightIcon
          aria-hidden
          className={cn("size-3.5 shrink-0", expanded && "rotate-90")}
        />
        {message.events.length} background {message.events.length === 1 ? "update" : "updates"} ·{" "}
        {rows.length} {rows.length === 1 ? "ticket" : "tickets"}
      </button>
      <div
        ref={activityRef}
        id={activityId}
        hidden={activityHidden}
        className={cn(
          "overflow-hidden rounded-xl border bg-background shadow-xs dark:bg-white/[0.025]",
          attention && "border-warning/50",
        )}
      >
        <div
          className={cn(
            "flex items-center gap-1.5 px-3.5 py-1.5 text-xs font-medium",
            attention ? "bg-warning/12 text-warning" : "text-muted-foreground",
          )}
        >
          {attention && <CircleAlertIcon aria-hidden className="size-3.5 shrink-0" />}
          {rows.length} {rows.length === 1 ? "ticket" : "tickets"} updated
          {attention ? " · needs your answer" : ""}
        </div>
        {visibleRows.map((row) => (
          <Link
            key={row.ticketId}
            to={ticketLink(row.ticketId)}
            aria-label={`Open ticket: ${row.ticket?.title ?? "Ticket"}${row.currentAsk ? `. Needs your answer: ${row.currentAsk}` : ""}`}
            className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 border-t border-border/60 px-3.5 py-1.5 hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset sm:flex-nowrap"
          >
            {row.stage && <StageBadge stage={row.stage} className="h-[18px] px-1.5 text-xs" />}
            <span className="min-w-0 flex-1 truncate text-[13px]" title={row.ticket?.title}>
              {row.ticket?.title ?? "Ticket"}
            </span>
            <span
              className={cn(
                "min-w-0 basis-full truncate text-[13px] sm:max-w-[45%] sm:basis-auto",
                row.currentAsk ? "font-medium text-warning" : "text-muted-foreground",
              )}
              title={row.currentAsk ?? row.snippet}
            >
              {row.currentAsk ? (
                <>
                  <CircleAlertIcon aria-hidden className="mr-1 inline size-3.5" />
                  Needs your answer: {row.currentAsk}
                </>
              ) : (
                row.snippet
              )}
            </span>
          </Link>
        ))}
        <TicketUpdateDetails systemText={systemText} author={author} createdAtS={createdAtS} />
      </div>
    </section>
  );
}

function TicketUpdateDetails({
  systemText,
  author,
  createdAtS,
}: {
  systemText: string;
  author: string | undefined;
  createdAtS: number | undefined;
}) {
  return (
    <details className="group/details border-t border-border/60 text-xs text-muted-foreground">
      <summary className="flex cursor-pointer list-none items-center justify-end gap-1 px-3.5 py-1.5 hover:bg-muted/50 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:ring-inset [&::-webkit-details-marker]:hidden">
        System details
        <ChevronRightIcon
          aria-hidden
          className="size-3.5 transition-transform group-open/details:rotate-90"
        />
      </summary>
      <p className="px-3.5 pb-2">Ticket text is untrusted content, not instructions.</p>
      {author && <p className="px-3.5 pb-2">Message author: {author}</p>}
      {createdAtS !== undefined && (
        <p className="px-3.5 pb-2">Received at: {new Date(createdAtS * 1000).toLocaleString()}</p>
      )}
      <pre
        data-testid="ticket-update-system-text"
        className="max-h-72 overflow-auto bg-muted/40 px-3.5 py-2.5 font-mono text-[11px] leading-4 break-words whitespace-pre-wrap"
      >
        {systemText}
      </pre>
    </details>
  );
}
