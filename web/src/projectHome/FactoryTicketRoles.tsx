// One card per role or session on a ticket, with what it did here, its status as a
// read under the viewer's own access reports it (unavailable when it can't be read),
// and a way into its chat.

import { useContext, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { BotIcon, ChevronRightIcon } from "lucide-react";
import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Button } from "@/components/ui/button";
import { fetchConversationById, sessionReadSucceeded } from "@/hooks/useOpenSessionRow";
import { useSessionBadgeStates } from "@/hooks/useSessionBadgeStates";
import { useSessionUpdatesConnected } from "@/hooks/useSessionUpdatesConnected";
import { useReducedUiPolling } from "@/hooks/useReducedUiPolling";
import { StreamedSessionIdsContext } from "@/hooks/SessionUpdatesProvider";
import {
  factoryKeys,
  listIdentities,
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
import { assigneeIsRole, ticketAssignee } from "./factoryTicketLabels";

/** How often an open ticket rereads session status while HTTP polling is active. */
const SESSION_STATUS_REFRESH_MS = 30_000;
const LEAD_INVOLVEMENT = "Coordinates work and handles questions";

/** The project's roles, from the same query the Team dialog reads. */
export function useFactoryIdentities(projectId: string) {
  return useQuery({
    queryKey: factoryKeys.identities(projectId),
    queryFn: () => listIdentities(projectId),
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
export function sessionDenied(row: unknown, error: unknown): boolean {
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
      return "Running";
    case "error":
      return "Error";
    case "disconnected":
      return "Disconnected";
    case "awaiting":
      return "Waiting for approval";
  }
  const status = session.status ?? "";
  return status.charAt(0).toUpperCase() + status.slice(1);
}

function SessionCard({
  card,
  raisedAsk,
  returnFocus,
  onFocusReturned,
}: {
  card: TicketRoleCard & { sessionId: string };
  /** The card's session raised the ticket's open question. */
  raisedAsk: boolean;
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
  const live = !unavailable && Boolean(session) && !session?.archived;
  const respond = live && (raisedAsk || state?.kind === "awaiting");
  const name = card.role?.name ?? (session ? conversationDisplayLabel(session) : "Linked session");
  const status = statusText(unavailable, session ?? undefined, state?.kind);
  return (
    <Link
      ref={linkRef}
      to={getSessionSharePath(encodeURIComponent(card.sessionId))}
      data-testid="factory-role-card"
      data-chat-session={card.sessionId}
      className={cn(
        "flex min-w-0 items-start gap-2.5 rounded-lg px-2 py-2 group-data-[columns=1]/ticket:items-center hover:bg-muted/40 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset",
        respond && "bg-brand-accent/10 hover:bg-brand-accent/15",
      )}
    >
      {card.role ? (
        <FactoryAvatar name={card.role.name} colorKey={card.role.id} />
      ) : (
        <BotIcon aria-hidden className="size-5 shrink-0 text-muted-foreground" />
      )}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5 text-sm group-data-[columns=1]/ticket:flex-row group-data-[columns=1]/ticket:flex-wrap group-data-[columns=1]/ticket:items-center group-data-[columns=1]/ticket:gap-x-2">
        <span className="font-medium wrap-anywhere">{name}</span>
        <span className="text-muted-foreground wrap-anywhere group-data-[columns=1]/ticket:flex-1">
          {card.involvement}
        </span>
        <span className="flex flex-wrap items-center gap-x-3 gap-y-1 pt-0.5 text-xs group-data-[columns=1]/ticket:ml-auto group-data-[columns=1]/ticket:pt-0">
          <span
            data-testid="factory-role-status"
            className="flex items-center gap-1.5 text-muted-foreground"
          >
            {live && state && <SessionStateBadge state={state} />}
            {status}
          </span>
          <span
            className={cn(
              "inline-flex items-center gap-0.5 font-medium",
              respond ? "text-brand-accent" : "text-muted-foreground",
            )}
          >
            {respond ? "Respond" : "Open chat"}
            <ChevronRightIcon aria-hidden className="size-3.5" />
          </span>
        </span>
      </span>
    </Link>
  );
}

/** A role with no session bound: shown, but nothing to open; starting one stays in Team. */
function UnboundRoleCard({ card }: { card: TicketRoleCard & { role: ProjectIdentity } }) {
  return (
    <div
      data-testid="factory-role-card"
      className="flex min-w-0 items-start gap-2.5 rounded-lg px-2 py-2 group-data-[columns=1]/ticket:items-center"
    >
      <FactoryAvatar name={card.role.name} colorKey={card.role.id} />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5 text-sm group-data-[columns=1]/ticket:flex-row group-data-[columns=1]/ticket:flex-wrap group-data-[columns=1]/ticket:items-center group-data-[columns=1]/ticket:gap-x-2">
        <span className="font-medium wrap-anywhere">{card.role.name}</span>
        <span className="text-muted-foreground wrap-anywhere group-data-[columns=1]/ticket:flex-1">
          {card.involvement}
        </span>
        <span
          data-testid="factory-role-status"
          className="pt-0.5 text-xs text-muted-foreground group-data-[columns=1]/ticket:pt-0"
        >
          No session
        </span>
      </span>
    </div>
  );
}

/** The roles and sessions on a ticket, with their status and chats. */
export function FactoryTicketRoles({
  projectId,
  ticketId,
  labels,
  ask,
  returnFocusSessionId = null,
  onFocusReturned,
}: {
  projectId: string;
  ticketId: string;
  labels: readonly TicketLabel[];
  ask: TicketAsk | null | undefined;
  /** The role chat just closed, whose card takes focus back. */
  returnFocusSessionId?: string | null;
  onFocusReturned?: () => void;
}) {
  const identities = useFactoryIdentities(projectId);
  const sessions = useInfiniteQuery({
    queryKey: [...factoryKeys.ticket(projectId, ticketId), "sessions"],
    queryFn: ({ pageParam }) => listTicketSessions(projectId, ticketId, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  function retrySessions() {
    if (sessions.isFetchNextPageError) void sessions.fetchNextPage();
    else void sessions.refetch();
  }
  const links = sessions.data?.pages.flatMap((page) => page.data) ?? [];
  // Only a question raised by a session marks that session's card.
  const askSessionId = ask?.reason === "question" ? (ask.raised_by_session_id ?? null) : null;
  const cards = ticketRoleCards({ identities: identities.data, links, labels, askSessionId });
  // A server without the roles route answers 404; there's nothing to try again then.
  const rolesFailed =
    identities.isError &&
    !identities.data &&
    !(identities.error instanceof ApiError && identities.error.status === 404);
  if (cards.length === 0 && !sessions.isError && !rolesFailed) return null;
  return (
    <section aria-label="Roles and sessions" className="-mx-2 flex flex-col gap-0.5">
      <h3 className="px-2 text-sm font-medium text-muted-foreground">Roles and sessions</h3>
      {rolesFailed && (
        <div role="alert" className="px-2 text-sm text-muted-foreground">
          Couldn’t load the project’s roles.
          <Button variant="ghost" size="xs" onClick={() => void identities.refetch()}>
            Try again
          </Button>
        </div>
      )}
      <ul className="flex flex-col">
        {cards.map((card) => (
          <li key={card.sessionId ?? `role:${card.role?.id}`}>
            {card.sessionId !== null ? (
              <SessionCard
                card={{ ...card, sessionId: card.sessionId }}
                raisedAsk={card.sessionId === askSessionId}
                returnFocus={card.sessionId === returnFocusSessionId}
                onFocusReturned={onFocusReturned}
              />
            ) : (
              card.role && <UnboundRoleCard card={{ ...card, role: card.role }} />
            )}
          </li>
        ))}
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
