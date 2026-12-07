import { PersonaAvatar } from "@/components/PersonaAvatar";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useCanStartSideChat } from "@/hooks/usePermissions";
import { useSession } from "@/hooks/useSession";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { useNavigate } from "@/lib/routing";
import { supportsSideChat } from "@/lib/sideChat";
import { ticketQuote } from "./projectTicketDraft";
import { startSideChat } from "./startSideChat";
import { ticketAskTarget } from "./ticketPersonaAgents";
import { useProjectAgentSession } from "./useProjectAgentSession";
import { useProjectIdentities } from "./useProjectIdentities";

/**
 * Asks the ticket's role, or the Lead, in a side chat with the ticket quoted: it answers now,
 * without interrupting its work or posting on the ticket. Shown only to people who may start a
 * side chat there.
 */
export function TicketAskButton({
  projectId,
  ticket,
  disabled,
}: {
  projectId: string;
  ticket: Pick<ProjectTicket, "id" | "project_id" | "title" | "labels">;
  disabled?: boolean;
}) {
  const navigate = useNavigate();
  const lead = useProjectAgentSession(projectId);
  const identities = useProjectIdentities(projectId).data;
  const target = ticketAskTarget({
    identities: identities ?? [],
    labels: ticket.labels,
    leadSessionId: lead.sessionId,
  });
  const { session } = useSession(target?.sessionId);
  const canStart = useCanStartSideChat(target?.sessionId, session?.permissionLevel ?? null);
  if (!target || !session || session.archived || !supportsSideChat(session.harness, canStart))
    return null;
  const label = `Ask ${target.name} in a side chat`;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="text-muted-foreground"
          aria-label={label}
          data-testid="ticket-ask-side-chat"
          disabled={disabled}
          onClick={() =>
            startSideChat(navigate, {
              sessionId: target.sessionId,
              harness: session.harness,
              quote: ticketQuote(ticket),
            })
          }
        >
          <PersonaAvatar name={target.avatar} size="sm" />
          Ask
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top">
        {`${label}: it answers now, without interrupting its work or posting on the ticket.`}
      </TooltipContent>
    </Tooltip>
  );
}
