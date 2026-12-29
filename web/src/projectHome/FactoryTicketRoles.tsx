import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
// One card per role or session on a ticket, with what it did here, its status as a
// read under the viewer's own access reports it (unavailable when it can't be read),
// and a way into its chat.

import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { BotIcon } from "lucide-react";
import { awaitingStateCopy, SessionStateBadge } from "@/components/SessionStateBadge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { fetchConversationById, sessionReadSucceeded } from "@/hooks/useOpenSessionRow";
import { useSessionBadgeStates } from "@/hooks/useSessionBadgeStates";
import { useSessionUpdatesConnected } from "@/hooks/useSessionUpdatesConnected";
import { useReducedUiPolling } from "@/hooks/useReducedUiPolling";
import { StreamedSessionIdsContext } from "@/hooks/SessionUpdatesProvider";
import {
  factoryKeys,
  listTicketSessions,
  type IdentityPage,
  type ProjectIdentity,
  type TicketAsk,
  type TicketLabel,
} from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { findCachedListRow } from "@/lib/sessionListCache";
import { getSessionSharePath } from "@/lib/shareLink";
import { cn } from "@/lib/utils";
import { conversationDisplayLabel } from "@/shell/sidebarNav";
import { FactoryAvatar } from "./FactoryAvatar";
import { FactoryHarnessIcon, factorySessionHarness } from "./FactoryHarnessLabel";
import { CARD_TOOLTIP_GUARDS } from "./FactoryTicketLabelControls";
import { askAudience } from "./factoryTicketDecision";
import { assigneeIsRole, ticketAssignee } from "./factoryTicketLabels";

/** How often an open ticket rereads session status while HTTP polling is active. */
const SESSION_STATUS_REFRESH_MS = 30_000;
// Each infinite-query refresh rereads every page, so bound periodic requests.
const MAX_ROSTER_REFRESH_PAGES = 2;
const LEAD_INVOLVEMENT = "Coordinates work and handles questions";
const ROLE_ROW_CLASS =
  "col-span-full grid min-w-0 grid-cols-subgrid items-center gap-y-0.5 rounded-lg px-2 py-2 text-sm";
const ROLE_DESCRIPTION_CLASS =
  "col-span-full row-start-2 min-w-0 pl-[1.875rem] text-muted-foreground @xl/roles:col-span-1 @xl/roles:col-start-2 @xl/roles:row-start-1 @xl/roles:pl-0";
const ROLE_STATUS_CLASS =
  "col-start-2 row-start-1 flex shrink-0 items-center justify-end gap-1.5 text-right text-xs whitespace-nowrap text-muted-foreground @xl/roles:col-start-3";

/** The project's roles, from the same query the Team dialog reads. */
export function useFactoryIdentities(projectId: string) {
  return useQuery({
    ...factoryIdentitiesOptions(projectId),
  });
}

/** Each role by the session it's bound to; a binding may have ended since. */
export function rolesBySession(page: IdentityPage | undefined): Map<string, ProjectIdentity> {
  return new Map(
    (page?.data ?? []).flatMap((role) =>
      role.active_session_id ? [[role.active_session_id, role] as const] : [],
    ),
  );
}

/**
 * A session's row as the viewer can read it: null once a read finds it gone, undefined
 * until one succeeds. The cached list row only seeds it; a read under the viewer's
 * access still follows.
 */
export function useTicketSessionRow(sessionId: string | null) {
  const reducedPolling = useReducedUiPolling();
  const queryClient = useQueryClient();
  const connected = useSessionUpdatesConnected();
  const streamedIds = useContext(StreamedSessionIdsContext);
  const query = useQuery({
    queryKey: ["conversation-backfill", sessionId],
    meta: { sessionUpdates: reducedPolling === true },
    queryFn: () => fetchConversationById(sessionId!, queryClient),
    initialData: () => (sessionId ? findCachedListRow(queryClient, sessionId) : undefined),
    initialDataUpdatedAt: 0,
    staleTime: () =>
      reducedPolling && !sessionReadSucceeded(queryClient, sessionId)
        ? 0
        : SESSION_STATUS_REFRESH_MS,
    // The server caps its watch-set; an omitted card still needs the HTTP fallback.
    refetchInterval: (sessionQuery) =>
      reducedPolling &&
      connected &&
      sessionId !== null &&
      streamedIds.has(sessionId) &&
      sessionQuery.state.data &&
      sessionReadSucceeded(queryClient, sessionId) &&
      !sessionDenied(sessionQuery.state.data, sessionQuery.state.error)
        ? false
        : SESSION_STATUS_REFRESH_MS,
    retry: false,
    enabled: sessionId !== null && reducedPolling !== undefined,
  });
  return { query, denied: sessionDenied(query.data, query.error) };
}

/** A refusal or a deletion; a transient failure isn't one. */
function sessionDenied(row: unknown, error: unknown): boolean {
  return row === null || (error instanceof Error && /^40[13]\b/.test(error.message));
}

/**
 * Whether the selected session query has read a row the viewer can open.
 * A list row used as initial data is stale until that read succeeds.
 */
export function useSessionReadable(sessionId: string | null): boolean {
  const reducedPolling = useReducedUiPolling();
  const queryClient = useQueryClient();
  const { query } = useTicketSessionRow(reducedPolling ? sessionId : null);
  const legacy = useQuery({
    queryKey: ["factory", "session-readable", sessionId],
    queryFn: async () => (await fetchConversationById(sessionId!, queryClient)) !== null,
    staleTime: SESSION_STATUS_REFRESH_MS,
    refetchInterval: SESSION_STATUS_REFRESH_MS,
    retry: false,
    enabled: reducedPolling === false && sessionId !== null,
  });
  const readable = useSyncExternalStore(
    (notify) =>
      queryClient.getQueryCache().subscribe((event) => {
        if (
          event.query.queryKey[0] === "conversation-backfill" &&
          event.query.queryKey[1] === sessionId
        )
          notify();
      }),
    () => sessionReadSucceeded(queryClient, sessionId),
    () => false,
  );
  return reducedPolling
    ? readable && Boolean(query.data)
    : legacy.data === true && !sessionDenied(undefined, legacy.error);
}

/** One card on a ticket: a session, the role it works as, and what it did here. */
export interface TicketRoleCard {
  sessionId: string | null;
  role: ProjectIdentity | null;
  involvement: string;
}

/**
 * The ticket's cards: the Lead first, then linked sessions, then an assigned role and
 * the session that asked the open question when they aren't linked yet. A session
 * shows once.
 */
export function ticketRoleCards({
  identities,
  links,
  labels,
  askSessionId = null,
}: {
  identities: IdentityPage | undefined;
  links: readonly { session_id: string; involvement: string | null }[];
  labels: readonly TicketLabel[];
  askSessionId?: string | null;
}): TicketRoleCard[] {
  const bySession = rolesBySession(identities);
  const lead = identities?.data.find((role) => role.is_lead) ?? null;
  const cards: TicketRoleCard[] = [];
  const shown = new Set<string>();
  if (lead) {
    const leadLink = links.find((link) => link.session_id === lead.active_session_id);
    cards.push({
      sessionId: lead.active_session_id,
      role: lead,
      involvement: leadLink?.involvement || LEAD_INVOLVEMENT,
    });
    if (lead.active_session_id) shown.add(lead.active_session_id);
  }
  for (const link of links) {
    if (shown.has(link.session_id)) continue;
    shown.add(link.session_id);
    cards.push({
      sessionId: link.session_id,
      role: bySession.get(link.session_id) ?? null,
      involvement: link.involvement || "Linked to this ticket",
    });
  }
  const assignee = ticketAssignee(labels);
  const assigned = assignee
    ? identities?.data.find((role) => !role.is_lead && assigneeIsRole(assignee, role))
    : undefined;
  if (assigned && !(assigned.active_session_id && shown.has(assigned.active_session_id))) {
    cards.push({
      sessionId: assigned.active_session_id,
      role: assigned,
      involvement: "Assigned to this ticket",
    });
    if (assigned.active_session_id) shown.add(assigned.active_session_id);
  }
  if (askSessionId && !shown.has(askSessionId)) {
    cards.push({
      sessionId: askSessionId,
      role: bySession.get(askSessionId) ?? null,
      involvement: "Asked the open question",
    });
  }
  return cards;
}

/** The session's status as its row reports it; nothing is assumed for one not read. */
function statusText(
  unavailable: boolean,
  session: { archived?: boolean; status?: string } | undefined,
  kind: string | undefined,
): string {
  if (unavailable) return "Unavailable";
  if (!session) return "Loading…";
  if (session.archived) return "Archived";
  switch (kind) {
    case "running":
      return "";
    case "error":
      return "Error";
    case "disconnected":
      return "Disconnected";
    case "awaiting":
      return "Waiting for approval";
  }
  const status = session.status ?? "";
  if (status === "idle") return "";
  return status.charAt(0).toUpperCase() + status.slice(1);
}

function SessionCard({
  card,
  askStatus,
  serverState,
  serverReceivedAt,
  onRefreshNeededChange,
  onPromptAnswered,
  returnFocus,
  onFocusReturned,
}: {
  card: TicketRoleCard & { sessionId: string };
  /** Shown when the card's session raised the ticket's open question and has no other status. */
  askStatus: string | null;
  serverState?: string;
  serverReceivedAt?: number;
  onRefreshNeededChange: (sessionId: string, needed: boolean) => void;
  onPromptAnswered: () => void;
  /** Its chat just closed, so focus comes back here once. */
  returnFocus: boolean;
  onFocusReturned?: () => void;
}) {
  const linkRef = useRef<HTMLAnchorElement>(null);
  useEffect(() => {
    if (!returnFocus) return;
    linkRef.current?.focus();
    onFocusReturned?.();
  }, [returnFocus, onFocusReturned]);
  const { query, denied } = useTicketSessionRow(card.sessionId);
  const session = query.data;
  const badgeRows = useMemo(() => (session ? [session] : []), [session]);
  const [state] = useSessionBadgeStates(badgeRows);
  // A refusal, or no read yet that succeeded, is unavailable; a failed refresh keeps its row.
  const unavailable = denied || (query.isError && query.dataUpdatedAt === 0);
  const harness = unavailable ? null : factorySessionHarness(session);
  const live = !unavailable && Boolean(session) && !session?.archived;
  // Only a prompt in the session itself waits there; the ticket's question is answered on the ticket.
  const respond = live && state?.kind === "awaiting";
  const name = card.role?.name ?? (session ? conversationDisplayLabel(session) : "Linked session");
  const sessionStatus = statusText(unavailable, session ?? undefined, state?.kind);
  const count = session ? (state?.kind === "awaiting" ? state.count : 0) : undefined;
  const lastZeroAt = useRef(0);
  const previousCount = useRef(count);
  useEffect(() => {
    const answered = count === 0 && (previousCount.current ?? 0) > 0;
    previousCount.current = count;
    if (count === 0) {
      lastZeroAt.current = Date.now();
      if (answered && serverState !== undefined) onPromptAnswered();
    }
  });
  const awaiting = live && count !== undefined && count > 0;
  // A server row from before an answered prompt cannot age its replacement.
  const promptWaiting =
    awaiting &&
    serverState === "waiting on a prompt" &&
    serverReceivedAt !== undefined &&
    serverReceivedAt > lastZeroAt.current;
  const refreshNeeded = awaiting && !promptWaiting && serverState !== undefined;
  useEffect(() => {
    onRefreshNeededChange(card.sessionId, refreshNeeded);
    return () => onRefreshNeededChange(card.sessionId, false);
  }, [card.sessionId, refreshNeeded, onRefreshNeededChange]);
  const status =
    respond && state?.kind === "awaiting"
      ? promptWaiting
        ? "Waiting on a prompt"
        : awaitingStateCopy(state).label
      : live && askStatus && !sessionStatus
        ? askStatus
        : sessionStatus;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          ref={linkRef}
          to={getSessionSharePath(encodeURIComponent(card.sessionId))}
          data-testid="factory-role-card"
          data-chat-session={card.sessionId}
          className={cn(
            ROLE_ROW_CLASS,
            "hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset",
            respond && "bg-brand-accent/10 hover:bg-brand-accent/15",
          )}
        >
          <span className="col-start-1 row-start-1 flex min-w-0 items-center gap-2.5">
            {card.role ? (
              <FactoryAvatar name={card.role.name} colorKey={card.role.id} />
            ) : harness ? (
              <FactoryHarnessIcon agent={harness} className="size-5" />
            ) : (
              <BotIcon aria-hidden className="size-5 shrink-0 text-muted-foreground" />
            )}
            <span className="min-w-0 truncate font-medium">{name}</span>
          </span>
          <span className={cn("truncate", ROLE_DESCRIPTION_CLASS)}>{card.involvement}</span>
          <span
            data-testid="factory-role-status"
            className={cn(ROLE_STATUS_CLASS, respond && "text-brand-accent")}
          >
            {live && state && state.kind !== "awaiting" && <SessionStateBadge state={state} />}
            {status}
          </span>
        </Link>
      </TooltipTrigger>
      <TooltipContent
        {...CARD_TOOLTIP_GUARDS}
        className="max-w-72 whitespace-pre-wrap wrap-anywhere"
      >
        {`${name}\n${card.involvement}`}
      </TooltipContent>
    </Tooltip>
  );
}

/** A role with no session bound: shown, but nothing to open; starting one stays in Team. */
function UnboundRoleCard({ card }: { card: TicketRoleCard & { role: ProjectIdentity } }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div
          data-testid="factory-role-card"
          tabIndex={0}
          className={cn(
            ROLE_ROW_CLASS,
            "outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset",
          )}
        >
          <span className="col-start-1 row-start-1 flex min-w-0 items-center gap-2.5">
            <FactoryAvatar name={card.role.name} colorKey={card.role.id} />
            <span className="min-w-0 truncate font-medium">{card.role.name}</span>
          </span>
          <span className={cn("truncate", ROLE_DESCRIPTION_CLASS)}>{card.involvement}</span>
          <span data-testid="factory-role-status" className={ROLE_STATUS_CLASS}>
            No session
          </span>
        </div>
      </TooltipTrigger>
      <TooltipContent
        {...CARD_TOOLTIP_GUARDS}
        className="max-w-72 whitespace-pre-wrap wrap-anywhere"
      >
        {`${card.role.name}\n${card.involvement}`}
      </TooltipContent>
    </Tooltip>
  );
}

/** The roles and sessions on a ticket, with their status and chats. */
export function FactoryTicketRoles({
  projectId,
  ticketId,
  labels,
  ask,
  viewerId,
  returnFocusSessionId = null,
  onFocusReturned,
}: {
  projectId: string;
  ticketId: string;
  labels: readonly TicketLabel[];
  ask: TicketAsk | null | undefined;
  /** Whether the question waits on this person picks the asker's wording. */
  viewerId: string | null;
  /** The role chat just closed, whose card takes focus back. */
  returnFocusSessionId?: string | null;
  onFocusReturned?: () => void;
}) {
  const [sessionsNeedingRefresh, setSessionsNeedingRefresh] = useState<Set<string>>(
    () => new Set(),
  );
  const onRefreshNeededChange = useCallback((sessionId: string, needed: boolean) => {
    setSessionsNeedingRefresh((previous) => {
      if (previous.has(sessionId) === needed) return previous;
      const next = new Set(previous);
      if (needed) next.add(sessionId);
      else next.delete(sessionId);
      return next;
    });
  }, []);
  const queryClient = useQueryClient();
  const sessions = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "sessions"],
    queryFn: async ({ pageParam }) => {
      const page = await listTicketSessions(projectId, ticketId, pageParam);
      return { ...page, receivedAt: Date.now() };
    },
    refetchInterval: (query) =>
      sessionsNeedingRefresh.size > 0 &&
      (query.state.data?.pages.length ?? 0) <= MAX_ROSTER_REFRESH_PAGES
        ? 60_000
        : false,
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  const identities = useQuery({
    ...factoryIdentitiesOptions(projectId),
    refetchInterval:
      sessionsNeedingRefresh.size > 0 &&
      (sessions.data?.pages.length ?? 0) <= MAX_ROSTER_REFRESH_PAGES
        ? 60_000
        : false,
  });
  const { refetch: refetchSessions } = sessions;
  const { refetch: refetchIdentities } = identities;
  // Cancel pre-answer reads before they can age the next prompt.
  const onPromptAnswered = useCallback(() => {
    // Read live fetch state; a render-time snapshot can miss a read that just started.
    const fetching = (queryKey: readonly unknown[]) =>
      queryClient.isFetching({ queryKey, exact: true }) > 0;
    if (fetching([...factoryKeys.ticket(projectId, ticketId), "sessions"])) void refetchSessions();
    if (fetching(factoryIdentitiesOptions(projectId).queryKey)) void refetchIdentities();
  }, [queryClient, projectId, ticketId, refetchSessions, refetchIdentities]);
  function retrySessions() {
    if (sessions.isFetchNextPageError) void sessions.fetchNextPage();
    else void sessions.refetch();
  }
  const links = sessions.data?.pages.flatMap((page) => page.data) ?? [];
  const serverRows = new Map(
    sessions.data?.pages.flatMap((page) =>
      page.data.map(
        (link) => [link.session_id, { state: link.state, receivedAt: page.receivedAt }] as const,
      ),
    ),
  );
  // Only a question raised by a session marks that session's card.
  const askSessionId = ask?.reason === "question" ? (ask.raised_by_session_id ?? null) : null;
  const cards = ticketRoleCards({ identities: identities.data, links, labels, askSessionId });
  const askStatus =
    ask && askSessionId
      ? askAudience(ask, viewerId).kind === "you"
        ? "Asked you a question"
        : "Asked a question"
      : null;
  // A server without the roles route answers 404; there's nothing to try again then.
  const rolesFailed =
    identities.isError &&
    !identities.data &&
    !(identities.error instanceof ApiError && identities.error.status === 404);
  if (cards.length === 0 && !sessions.isError && !rolesFailed) return null;
  return (
    <section
      aria-label="Roles and sessions"
      className="@container/roles -mx-2 flex min-w-0 flex-col gap-0.5"
    >
      <h3 className="px-2 text-sm font-medium text-muted-foreground">Roles and sessions</h3>
      {rolesFailed && (
        <div role="alert" className="px-2 text-sm text-muted-foreground">
          Couldn’t load the project’s roles.
          <Button variant="ghost" size="xs" onClick={() => void identities.refetch()}>
            Try again
          </Button>
        </div>
      )}
      <ul className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] gap-x-2.5 @xl/roles:grid-cols-[minmax(0,1fr)_minmax(0,1.5fr)_auto]">
        {cards.map((card) => {
          const activeSession = card.role?.active_session;
          const serverRow =
            (card.sessionId ? serverRows.get(card.sessionId) : undefined) ??
            (activeSession?.id === card.sessionId
              ? { state: activeSession.state, receivedAt: identities.dataUpdatedAt }
              : undefined);
          return (
            <li
              key={card.sessionId ?? `role:${card.role?.id}`}
              className="col-span-full grid min-w-0 grid-cols-subgrid"
            >
              {card.sessionId !== null ? (
                <SessionCard
                  card={{ ...card, sessionId: card.sessionId }}
                  askStatus={card.sessionId === askSessionId ? askStatus : null}
                  serverState={serverRow?.state}
                  serverReceivedAt={serverRow?.receivedAt}
                  onRefreshNeededChange={onRefreshNeededChange}
                  onPromptAnswered={onPromptAnswered}
                  returnFocus={card.sessionId === returnFocusSessionId}
                  onFocusReturned={onFocusReturned}
                />
              ) : (
                card.role && <UnboundRoleCard card={{ ...card, role: card.role }} />
              )}
            </li>
          );
        })}
      </ul>
      {sessions.isError && (
        <div role="alert" className="px-2 text-sm text-muted-foreground">
          {links.length === 0
            ? "Couldn’t load linked sessions."
            : "Couldn’t load more linked sessions."}
          <Button variant="ghost" size="xs" onClick={retrySessions}>
            Try again
          </Button>
        </div>
      )}
      {sessions.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="self-start"
          disabled={sessions.isFetchingNextPage}
          onClick={() => void sessions.fetchNextPage()}
        >
          {sessions.isFetchingNextPage ? "Loading…" : "Load more linked sessions"}
        </Button>
      )}
    </section>
  );
}
