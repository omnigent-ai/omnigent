import { useMemo } from "react";
import {
  type InfiniteData,
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useProjects } from "@/hooks/useConversations";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { createProject } from "@/lib/projectsApi";
import { useProjectIdForName } from "@/projectHome/projectRoute";
import { readActivityPage } from "@/projectHome/ticketActivityPages";
import {
  commentOnTicket,
  getTicket,
  getTicketSummary,
  getTicketStages,
  listTicketEvents,
  listTicketLabelKeys,
  listTickets,
  listTicketSessions,
  listRelatedTickets,
  linkRelatedTicket,
  setTicketOwner,
  setTicketSessionInvolvement,
  DEFAULT_TICKET_STAGES,
  TICKET_LATEST_POSITION,
  updateTicket,
  type EventPage,
  type TicketChanges,
  type TicketComment,
  type TicketEvent,
} from "@/lib/projectTicketsApi";

export function useProjectTicketsEnabled() {
  const info = useServerInfo();
  return info !== "loading" && info.project_tickets === true;
}

export function useTicketLifecycleEnabled() {
  const info = useServerInfo();
  return info !== "loading" && info.project_ticket_lifecycle === true;
}

export function useTicketInvolvementEnabled() {
  const info = useServerInfo();
  return info !== "loading" && info.project_ticket_agent_involvement === true;
}

export function useTicketStagesEnabled() {
  const info = useServerInfo();
  return info !== "loading" && info.project_ticket_stages === true;
}

/** The project's label keys, fetched while *enabled*, such as while a menu listing them is open. */
export function useTicketLabelKeys(projectId: string | null, enabled: boolean) {
  return useQuery({
    queryKey: ["project-tickets", projectId, "label-keys"],
    queryFn: () => listTicketLabelKeys(projectId!),
    enabled: projectId !== null && enabled,
    staleTime: 30_000,
  });
}

export function useTicketStages(projectId: string | null, includeUsage = false) {
  const supported = useTicketStagesEnabled();
  const defaults = DEFAULT_TICKET_STAGES;
  const query = useQuery({
    queryKey: ["project-tickets", projectId, "stages", includeUsage],
    queryFn: () => getTicketStages(projectId!, includeUsage),
    enabled: projectId !== null && supported,
    refetchInterval: 5000,
  });
  return {
    ...query,
    supported,
    isPending: supported && projectId !== null && query.isPending,
    data: supported && projectId !== null ? query.data : defaults,
  };
}

export function useTicketProject(projectName: string) {
  const projects = useProjects();
  // The open project's own ID, so a same-named project never stands in for it.
  const projectId = useProjectIdForName(projectName);
  const client = useQueryClient();
  const ensure = useMutation({
    mutationFn: async () => projectId ?? (await createProject(projectName)).id,
    onSuccess: () => client.invalidateQueries({ queryKey: ["projects"] }),
  });
  return { projectId, projects, ensure };
}

export function useTickets(
  projectId: string | null,
  stageId?: string,
  enabled = true,
  mine = false,
) {
  const supported = useTicketStagesEnabled();
  return useInfiniteQuery({
    queryKey: [
      "project-tickets",
      projectId,
      "board",
      stageId,
      supported,
      ...(mine ? ["mine"] : []),
    ],
    queryFn: ({ pageParam }) =>
      listTickets(projectId!, {
        stage_id: stageId,
        after: pageParam,
        ...(!supported ? { legacy: true } : {}),
        ...(mine ? { mine: true } : {}),
      }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => (page.has_more ? (page.last_id ?? undefined) : undefined),
    enabled: projectId !== null && enabled,
    refetchInterval: 5000,
  });
}

export function useTicketSummary(projectId: string | null) {
  const info = useServerInfo();
  const supported = info !== "loading" && info.project_ticket_summary === true;
  const query = useQuery({
    queryKey: ["project-tickets", projectId, "summary"],
    queryFn: () => getTicketSummary(projectId!),
    enabled: projectId !== null && supported,
    refetchInterval: 5000,
  });
  return { ...query, data: supported ? query.data : undefined };
}

/** Callers page the explicit selection before requesting it; no board-wide scan. */
export function useTicketSelection(projectId: string | null, ticketIds: readonly string[]) {
  return useQueries({
    queries: ticketIds.map((ticketId) => ({
      queryKey: ["project-tickets", projectId, ticketId],
      queryFn: () => getTicket(projectId!, ticketId),
      enabled: projectId !== null,
      refetchInterval: 5000,
    })),
  });
}

export function useTicket(projectId: string, ticketId: string) {
  return useQuery({
    queryKey: ["project-tickets", projectId, ticketId],
    queryFn: () => getTicket(projectId, ticketId),
    refetchInterval: 5000,
  });
}

export function useTicketEvents(projectId: string, ticketId: string, kind?: TicketEvent["kind"]) {
  return useInfiniteQuery({
    queryKey: ["project-tickets", projectId, ticketId, "events", kind],
    queryFn: ({ pageParam }) => listTicketEvents(projectId, ticketId, pageParam, kind),
    initialPageParam: -1,
    getNextPageParam: (page) => (page.has_more ? page.last_position : undefined),
    refetchInterval: 5000,
  });
}

/**
 * A ticket's activity in time order, with `complete` once the whole history is loaded.
 * A server that can read backwards opens on the newest page and each further page loads
 * older events (`loadsOlder`). Older servers page forwards from the oldest event instead.
 * Each refresh reads only the events added since, however far back the reader has scrolled.
 */
export function useTicketActivity(projectId: string, ticketId: string) {
  const info = useServerInfo();
  const known = info !== "loading";
  const loadsOlder = known && info.project_ticket_events_before === true;
  const client = useQueryClient();
  const queryKey = ["project-tickets", projectId, ticketId, "activity", loadsOlder];
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) =>
      readActivityPage({
        cached: client.getQueryData<InfiniteData<EventPage, number>>(queryKey),
        pageParam,
        loadsOlder,
        readPage: (param) =>
          loadsOlder
            ? listTicketEvents(projectId, ticketId, -1, undefined, param)
            : listTicketEvents(projectId, ticketId, param),
        readAfter: (position) => listTicketEvents(projectId, ticketId, position),
      }),
    initialPageParam: loadsOlder ? TICKET_LATEST_POSITION : -1,
    getNextPageParam: (page) => {
      if (!page.has_more) return undefined;
      if (!loadsOlder) return page.last_position;
      // The next page holds the events before this page's oldest one.
      return page.data.length > 0 ? page.data[0].position : undefined;
    },
    enabled: known,
    refetchInterval: 5000,
  });
  const pages = query.data?.pages;
  const events = useMemo(() => {
    if (!pages) return [];
    return (loadsOlder ? [...pages].reverse() : pages).flatMap((page) => page.data);
  }, [pages, loadsOlder]);
  return { ...query, events, loadsOlder, complete: query.isSuccess && !query.hasNextPage };
}

export function useTicketSessions(projectId: string, ticketId: string) {
  return useInfiniteQuery({
    queryKey: ["project-tickets", projectId, ticketId, "sessions"],
    queryFn: ({ pageParam }) => listTicketSessions(projectId, ticketId, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => (page.has_more ? (page.last_id ?? undefined) : undefined),
    refetchInterval: 5000,
  });
}

export function useRelatedTickets(projectId: string | null, ticketId: string | null) {
  return useInfiniteQuery({
    queryKey: ["project-tickets", projectId, ticketId, "related"],
    queryFn: ({ pageParam }) => listRelatedTickets(projectId!, ticketId!, pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page) => (page.has_more ? (page.last_id ?? undefined) : undefined),
    enabled: projectId !== null && ticketId !== null,
    staleTime: 15_000,
    refetchInterval: 5000,
  });
}

export function useTicketActions(projectId: string) {
  const supported = useTicketStagesEnabled();
  const client = useQueryClient();
  const refresh = () => client.invalidateQueries({ queryKey: ["project-tickets", projectId] });
  // A person's comment or label edit can answer a Needs response ask; drop it from the Inbox now.
  const refreshWithAsks = () => {
    void client.invalidateQueries({ queryKey: ["inbox-ticket-requests"] });
    return refresh();
  };
  const update = useMutation({
    mutationFn: ({ id, changes }: { id: string; changes: TicketChanges }) =>
      supported ? updateTicket(projectId, id, changes) : updateTicket(projectId, id, changes, true),
    onSuccess: refreshWithAsks,
  });
  const comment = useMutation({
    mutationFn: ({ id, body }: { id: string; body: TicketComment }) =>
      commentOnTicket(projectId, id, body),
    onSuccess: refreshWithAsks,
  });
  const link = useMutation({
    mutationFn: ({
      id,
      relatedId,
      action,
    }: {
      id: string;
      relatedId: string;
      action: "attach" | "remove";
    }) => linkRelatedTicket(projectId, id, relatedId, action),
    onSuccess: refresh,
  });
  const owner = useMutation({
    mutationFn: ({ id, ownerId }: { id: string; ownerId: string }) =>
      setTicketOwner(projectId, id, ownerId),
    onSuccess: refresh,
  });
  const involvement = useMutation({
    mutationFn: ({ id, sessionId, text }: { id: string; sessionId: string; text: string }) =>
      setTicketSessionInvolvement(projectId, id, sessionId, text),
    onSuccess: refresh,
  });
  return { update, comment, link, involvement, owner };
}
