// Compact router snapshots keep their original provenance and payload behind System details.

import { type ReactNode, useState } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, CircleAlertIcon } from "lucide-react";
import { useSession } from "@/hooks/useSession";
import { useProjects } from "@/hooks/useConversations";
import { useViewerId } from "@/hooks/useViewerId";
import {
  factoryKeys,
  getTicket,
  listSharedFactoryProjects,
  type FactorySettings,
} from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { ApiError, fetchSessionItemsPage } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import {
  type TicketUpdateMessage,
  ticketUpdateSnippet,
  ticketQuestionMatches,
} from "@/lib/ticketUpdateMessage";
import { StageBadge } from "@/projectHome/FactoryStageAppearance";
import { askAudience } from "@/projectHome/factoryTicketDecision";
import { projectHomePath, projectTicketPanelSearch } from "@/projectHome/projectHomeNavigation";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";
import { dropDraftsOnRefusal, factoryDraftSender } from "@/projectHome/factoryTicketDrafts";

async function receiptTimestamp(
  sessionId: string,
  messageId: string,
  signal: AbortSignal,
  olderThan?: string,
): Promise<number | null> {
  const page = await fetchSessionItemsPage(sessionId, { olderThan, signal });
  const item = page.items.find((entry) => entry.id === messageId);
  if (item) return item.created_at ?? null;
  const oldestId = page.items[0]?.id;
  return page.hasMore && oldestId && oldestId !== olderThan
    ? receiptTimestamp(sessionId, messageId, signal, oldestId)
    : null;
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
  const { session } = useSession(featureOn ? sessionId : null);
  const projectId =
    featureOn && session?.labels?.["omnigent.project_identity_id"] ? session.projectId : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    retry: false,
  });
  const projects = useProjects({ enabled: Boolean(projectId) && settings.data?.enabled === true });
  const ownName = projects.data?.find((entry) => entry.id === projectId)?.name;
  const shared = useQuery({
    queryKey: ["factory", projectId, "ticket-update-project-name"],
    queryFn: () => sharedProjectName(projectId!),
    enabled:
      Boolean(projectId) && settings.data?.enabled === true && projects.isSuccess && !ownName,
    staleTime: 30_000,
    retry: false,
  });
  const projectName = ownName ?? (!shared.isError ? shared.data : null);
  return projectId && projectName && !settings.isError && settings.data?.enabled === true
    ? { projectId, projectName, settings: settings.data }
    : null;
}

export function TicketUpdatePreview({
  sessionId,
  messageId,
  fallback,
  ...props
}: {
  sessionId: string | null;
  messageId: string;
  author: string | undefined;
  fallback: ReactNode;
  message: TicketUpdateMessage;
  systemText: string;
  createdAtS: number | undefined;
}) {
  const project = useTicketUpdateProject(sessionId);
  return project ? (
    <div data-message-id={messageId} className="w-full">
      <TicketUpdateCards {...props} sessionId={sessionId} messageId={messageId} project={project} />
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
}: {
  message: TicketUpdateMessage;
  systemText: string;
  project: { projectId: string; projectName: string; settings: FactorySettings };
  createdAtS: number | undefined;
  author: string | undefined;
  sessionId: string | null;
  messageId: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const viewer = useViewerId();
  const client = useQueryClient();
  const receipt = useQuery({
    queryKey: ["session", sessionId, "ticket-update-time", messageId],
    queryFn: ({ signal }) => receiptTimestamp(sessionId!, messageId, signal),
    enabled:
      Boolean(sessionId) &&
      createdAtS === undefined &&
      message.events.some((event) => event.kind === "ask" || event.payload.ask === true),
    staleTime: Infinity,
    retry: false,
  });
  const receivedAt = createdAtS ?? (!receipt.isError ? receipt.data : null);
  const tickets = useQueries({
    queries: message.ticketIds.map((ticketId) => ({
      queryKey: factoryKeys.ticket(project.projectId, ticketId),
      queryFn: async () => {
        const reader = factoryDraftSender();
        const ownerReloadKey = factoryKeys.ticketOwnerReload(project.projectId, ticketId);
        const ownerConflict = client.getQueryData(ownerReloadKey);
        try {
          const ticket = await getTicket(project.projectId, ticketId);
          if (ownerConflict && client.getQueryData(ownerReloadKey) === ownerConflict)
            client.setQueryData(ownerReloadKey, null);
          return ticket;
        } catch (error) {
          dropDraftsOnRefusal(error, reader, project.projectId, ticketId);
          throw error;
        }
      },
      staleTime: 30_000,
      refetchInterval: message.events.some(
        (event) =>
          event.ticketId === ticketId && (event.kind === "ask" || event.payload.ask === true),
      )
        ? 30_000
        : false,
      retry: false,
    })),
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
      events.some(
        ({ kind, payload }) =>
          (kind === "ask" || payload.ask === true) &&
          (typeof (payload.question ?? payload.text) === "string"
            ? ask.question !== null &&
              ticketQuestionMatches(String(payload.question ?? payload.text), ask.question)
            : kind === "ask" && payload.question === null && payload.reason === ask.reason),
      )
        ? (ask.question ?? "A decision is waiting on you.")
        : null;
    const stage = project.settings.stages.stages.find((entry) => entry.id === ticket?.stage_id);
    const latest = events.at(-1)!;
    return { ticketId, ticket, stage, currentAsk, snippet: ticketUpdateSnippet(latest) };
  });
  return (
    <section
      aria-label="Ticket activity"
      className="w-full overflow-hidden rounded-xl border bg-background text-sm shadow-xs"
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}
        className="flex w-full items-center gap-1.5 px-3.5 py-2 text-left text-muted-foreground hover:bg-muted/50"
      >
        <ChevronRightIcon
          aria-hidden
          className={cn("size-3.5 shrink-0", expanded && "rotate-90")}
        />
        {message.events.length} background {message.events.length === 1 ? "update" : "updates"} ·{" "}
        {rows.length} {rows.length === 1 ? "ticket" : "tickets"}
        {author && <span className="ml-auto truncate text-xs">From {author}</span>}
      </button>
      {rows
        .filter((row) => expanded || row.currentAsk)
        .map((row) => (
          <Link
            key={row.ticketId}
            to={`${projectHomePath(project.projectName)}${projectTicketPanelSearch(
              row.ticketId,
              new URLSearchParams({ projectId: project.projectId }),
            )}`}
            aria-label={`Open ticket: ${row.ticket?.title ?? "Ticket"}${row.currentAsk ? `. Needs your answer: ${row.currentAsk}` : ""}`}
            className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 border-t px-3.5 py-2 hover:bg-muted/50 sm:flex-nowrap"
          >
            {row.stage && <StageBadge stage={row.stage} className="h-[18px] px-1.5 text-xs" />}
            <span className="min-w-0 flex-1 truncate font-medium">
              {row.ticket?.title ?? "Ticket"}
            </span>
            <span
              className={cn(
                "min-w-0 basis-full truncate text-[13px] sm:max-w-[45%] sm:basis-auto",
                row.currentAsk ? "font-medium text-warning" : "text-muted-foreground",
              )}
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
      <details className="border-t text-xs text-muted-foreground">
        <summary className="cursor-pointer px-3.5 py-2 text-right">System details</summary>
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
    </section>
  );
}
