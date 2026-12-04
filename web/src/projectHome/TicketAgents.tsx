import { useEffect, useMemo } from "react";
import { ChevronRightIcon, MessageSquareIcon } from "lucide-react";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { ticketResponseSession, type ProjectTicket } from "@/lib/projectTicketsApi";
import { useProjectAgentSession } from "./useProjectAgentSession";
import { Link } from "@/lib/routing";
import { projectOrchestratorPath } from "./projectHomeNavigation";
import { TicketError } from "./TicketControls";
import { TicketSessionLink } from "./TicketSessionLink";
import { ticketPersonaAgents } from "./ticketPersonaAgents";
import { useProjectIdentities } from "./useProjectIdentities";
import { useTicketActivity, useTicketSessions } from "./useProjectTickets";

export function TicketAgents({
  projectId,
  ticket,
  compact = true,
}: {
  projectId: string;
  ticket: ProjectTicket;
  /** One line per member; false stacks each one's role and status under its name. */
  compact?: boolean;
}) {
  const project = useProjectAgentSession(projectId);
  const query = useTicketSessions(projectId, ticket.id);
  const activity = useTicketActivity(projectId, ticket.id);
  const needsResponse = ticket.labels.some((label) => label.key === "needs-human");
  const { hasNextPage, isFetching, isError, fetchNextPage } = activity;
  // The server names the session that raised the open ask. Older servers don't, so
  // there the whole history loads to find it.
  const serverNamesAsker = ticket.waiting_on !== undefined;
  useEffect(() => {
    if (!serverNamesAsker && needsResponse && hasNextPage && !isFetching && !isError) {
      void fetchNextPage();
    }
  }, [serverNamesAsker, needsResponse, hasNextPage, isFetching, isError, fetchNextPage]);
  const responseSession = !needsResponse
    ? null
    : serverNamesAsker
      ? (ticket.waiting_on?.raised_by_session_id ?? null)
      : activity.isError
        ? null
        : ticketResponseSession(ticket, activity.events, activity.complete);
  const sessions = query.data?.pages.flatMap((page) => page.data) ?? [];
  const orchestratorId = project.sessionId;
  const orchestrator = sessions.find((session) => session.session_id === orchestratorId);
  const identities = useProjectIdentities(projectId).data;
  const personaNames = useMemo(
    () =>
      new Map(
        (identities ?? []).flatMap((identity) =>
          identity.active_session_id ? [[identity.active_session_id, identity.name] as const] : [],
        ),
      ),
    [identities],
  );
  const leadName = (orchestratorId && personaNames.get(orchestratorId)) || "Lead";
  // Personas get work through labels and routed turns, so they're often never linked.
  const personaAgents = ticketPersonaAgents({
    identities: identities ?? [],
    labels: ticket.labels,
    eventSessionIds: new Set(
      activity.events.flatMap((event) => (event.session_id ? [event.session_id] : [])),
    ),
    excludeSessionIds: new Set([
      ...(orchestratorId ? [orchestratorId] : []),
      ...sessions.map((session) => session.session_id),
    ]),
  });
  return (
    <section aria-label="Team members and sessions" className="-mx-2 space-y-1">
      <TicketError error={project.error ?? query.error} />
      <ul aria-label="Involved team members and sessions" className="flex flex-col">
        <li>
          {orchestratorId ? (
            <TicketSessionLink
              sessionId={orchestratorId}
              showStatus
              compact={compact}
              needsResponse={responseSession === orchestratorId}
              involvement={orchestrator?.involvement || "Coordinates work and handles questions"}
              label={leadName}
              icon={personaIcon(leadName)}
            />
          ) : (
            <Link
              to={projectOrchestratorPath(projectId)}
              aria-label="Open the Lead"
              className="flex items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset"
            >
              <MessageSquareIcon aria-hidden className="size-4 text-muted-foreground" />
              <span className="shrink-0 font-medium">Lead</span>
              <span className="min-w-0 flex-1 truncate text-muted-foreground">
                Coordinates work and handles questions
              </span>
              <span className="inline-flex shrink-0 items-center gap-0.5 text-xs font-medium text-muted-foreground">
                Open chat
                <ChevronRightIcon aria-hidden className="size-3.5" />
              </span>
            </Link>
          )}
        </li>
        {sessions
          .filter((session) => session.session_id !== orchestratorId)
          .map((session) => (
            <li key={session.session_id}>
              <TicketSessionLink
                sessionId={session.session_id}
                showStatus
                compact={compact}
                needsResponse={responseSession === session.session_id}
                involvement={session.involvement}
                label={personaNames.get(session.session_id)}
                icon={personaIcon(personaNames.get(session.session_id))}
              />
            </li>
          ))}
        {personaAgents.map((agent) => (
          <li key={agent.sessionId}>
            <TicketSessionLink
              sessionId={agent.sessionId}
              showStatus
              compact={compact}
              needsResponse={responseSession === agent.sessionId}
              involvement={agent.involvement}
              label={agent.name}
              icon={personaIcon(agent.name)}
            />
          </li>
        ))}
      </ul>
      {query.isPending && <Spinner aria-label="Loading agents" />}
      {query.hasNextPage && (
        <Button
          variant="ghost"
          size="sm"
          loading={query.isFetchingNextPage}
          onClick={() => void query.fetchNextPage()}
        >
          More agents
        </Button>
      )}
    </section>
  );
}

/** A persona's avatar for its Agents row; ordinary sessions keep their agent icon. */
function personaIcon(name: string | undefined) {
  return name ? <PersonaAvatar name={name} size="sm" /> : undefined;
}
