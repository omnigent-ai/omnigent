import type { ProjectIdentity } from "@/lib/projectsApi";
import { ASSIGNEE_LABEL_KEY } from "./TicketControls";

export interface TicketPersonaAgent {
  sessionId: string;
  name: string;
  involvement: string;
}

/**
 * Personas working a ticket without an explicit session link: the assignee,
 * and any whose current session wrote in the ticket's activity.
 */
export function ticketPersonaAgents({
  identities,
  labels,
  eventSessionIds,
  excludeSessionIds,
}: {
  identities: readonly ProjectIdentity[];
  labels: readonly { key: string; value?: string | null }[];
  eventSessionIds: ReadonlySet<string>;
  excludeSessionIds: ReadonlySet<string>;
}): TicketPersonaAgent[] {
  const assignees = new Set(
    labels
      .filter((label) => label.key === ASSIGNEE_LABEL_KEY && label.value)
      .map((label) => label.value!.trim().toLowerCase()),
  );
  const agents: TicketPersonaAgent[] = [];
  for (const identity of identities) {
    const sessionId = identity.active_session_id;
    if (!sessionId || excludeSessionIds.has(sessionId)) continue;
    const assigned = assignees.has(identity.name.trim().toLowerCase());
    if (!assigned && !eventSessionIds.has(sessionId)) continue;
    agents.push({
      sessionId,
      name: identity.name,
      involvement: assigned ? "Assigned to this ticket" : "Worked on this ticket",
    });
  }
  return agents;
}

export interface TicketAskTarget {
  sessionId: string;
  /** How the Ask names it: the role's name, or "the Lead". */
  name: string;
  /** The name its avatar is drawn from. */
  avatar: string;
}

/** Who a ticket's Ask goes to: the role it's assigned to, else the Lead. */
export function ticketAskTarget({
  identities,
  labels,
  leadSessionId,
}: {
  identities: readonly ProjectIdentity[];
  labels: readonly { key: string; value?: string | null }[];
  leadSessionId: string | null;
}): TicketAskTarget | null {
  const assignee = labels
    .find((label) => label.key === ASSIGNEE_LABEL_KEY && label.value?.trim())
    ?.value?.trim()
    .toLowerCase();
  const role = assignee
    ? identities.find(
        (identity) => identity.active_session_id && identity.name.trim().toLowerCase() === assignee,
      )
    : undefined;
  if (role?.active_session_id)
    return { sessionId: role.active_session_id, name: role.name, avatar: role.name };
  if (!leadSessionId) return null;
  const lead = identities.find((identity) => identity.active_session_id === leadSessionId)?.name;
  return {
    sessionId: leadSessionId,
    name: !lead || lead === "Lead" ? "the Lead" : lead,
    avatar: lead || "Lead",
  };
}
