import { useId, useState } from "react";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import { SessionAgentIcon } from "@/components/SessionAgentIcon";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { sessionAgentIdentity, type SessionAgentIdentity } from "@/lib/sessionAgentIdentity";
import { cn } from "@/lib/utils";
// Stacked orbs overlap by half. Every layer is opaque, the border and hover tints included, so
// no orb shows through another; the card-colored ring cuts each one out of the one beneath.
const ORB_CLASS =
  "relative size-6 rounded-full border border-[color-mix(in_srgb,var(--foreground)_14%,var(--card))] bg-card shadow-xs ring-2 ring-card hover:z-10 focus-visible:z-10";
/** An opaque hover tint, unlike the translucent `bg-muted`. */
const ORB_HOVER_CLASS = "hover:bg-[color-mix(in_srgb,var(--foreground)_7%,var(--card))]";
/** Orbs shown before the rest fold into one "+N" orb. */
export const VISIBLE_AGENT_ORBS = 3;
/** The first orb's width, then what each stacked orb adds (size-6, -space-x-3), in px. */
const ORB_PX = 24;
const STACK_STEP_PX = 12;

type TicketAgentOrb = { persona: string } | { agent: SessionAgentIdentity };

/** One orb per persona, then one per remaining agent kind. */
export function ticketAgentOrbs(agents: NonNullable<ProjectTicket["agents"]>) {
  const orbs = new Map<string, TicketAgentOrb>();
  for (const agent of agents) {
    if (agent.persona) {
      orbs.set(`persona:${agent.persona}`, { persona: agent.persona });
      continue;
    }
    const identity = sessionAgentIdentity({ agentName: agent.agent_name, harness: agent.harness });
    if (identity) orbs.set(`agent:${identity.name.toLowerCase()}`, { agent: identity });
  }
  return orbs;
}

/** How many orbs the card draws: up to three, then one "+N" for the rest. */
export function stackedOrbCount(orbs: number, hasMore = false) {
  if (!orbs) return 0;
  return Math.min(orbs, VISIBLE_AGENT_ORBS) + (orbs > VISIBLE_AGENT_ORBS || hasMore ? 1 : 0);
}

function orbName(orb: TicketAgentOrb) {
  return "persona" in orb ? orb.persona : orb.agent.displayName;
}

/** Holds the card footer's space for the agent icons, which are drawn over it. */
export function TicketAgentIconsSpace({ ticket }: { ticket: ProjectTicket }) {
  const count = stackedOrbCount(
    ticketAgentOrbs(ticket.agents ?? []).size,
    ticket.agents_has_more === true,
  );
  if (!count) return null;
  return (
    <span
      aria-hidden
      className="h-6 shrink-0"
      style={{ width: ORB_PX + (count - 1) * STACK_STEP_PX }}
    />
  );
}

export function TicketAgentIcons({
  ticket,
  className,
}: {
  ticket: ProjectTicket;
  className?: string;
}) {
  const orbs = [...ticketAgentOrbs(ticket.agents ?? [])];
  if (!orbs.length) return null;
  const hidden = orbs.slice(VISIBLE_AGENT_ORBS);
  return (
    <div role="group" aria-label="Ticket agents" className={cn("z-10 flex -space-x-3", className)}>
      {orbs.slice(0, VISIBLE_AGENT_ORBS).map(([key, orb]) =>
        "persona" in orb ? (
          <span
            key={key}
            role="img"
            aria-label={orb.persona}
            title={orb.persona}
            className={`inline-flex items-center justify-center ${ORB_CLASS}`}
          >
            <PersonaAvatar name={orb.persona} size="sm" />
          </span>
        ) : (
          <SessionAgentIcon
            key={key}
            agent={orb.agent}
            className={`${ORB_CLASS} ${ORB_HOVER_CLASS}`}
            iconClassName="size-4"
          />
        ),
      )}
      {(hidden.length > 0 || ticket.agents_has_more) && (
        <MoreAgentsOrb
          names={hidden.map(([, orb]) => orbName(orb))}
          others={ticket.agents_has_more === true}
        />
      )}
    </div>
  );
}

/** "+2" for the agents past the first three, naming them on hover or tap. */
function MoreAgentsOrb({ names, others }: { names: string[]; others: boolean }) {
  const [open, setOpen] = useState(false);
  const cardId = useId();
  return (
    <HoverCard open={open} onOpenChange={setOpen} openDelay={150}>
      <HoverCardTrigger asChild>
        <button
          type="button"
          aria-label={names.length ? `${names.length} more agents` : "More agents"}
          aria-expanded={open}
          aria-controls={open ? cardId : undefined}
          onClick={() => setOpen(true)}
          onKeyDown={(event) => {
            if (event.key === "Escape") setOpen(false);
          }}
          className={cn(
            "inline-flex shrink-0 items-center justify-center text-[11px] font-medium text-muted-foreground tabular-nums outline-none focus-visible:ring-ring",
            ORB_CLASS,
            ORB_HOVER_CLASS,
          )}
        >
          {names.length ? `+${names.length}` : "+"}
        </button>
      </HoverCardTrigger>
      <HoverCardContent id={cardId} className="w-auto max-w-64 px-2.5 py-1.5 text-sm">
        <ul className="flex flex-col gap-0.5">
          {names.map((name) => (
            <li key={name} className="truncate font-medium">
              {name}
            </li>
          ))}
          {others && <li className="text-muted-foreground">and others</li>}
        </ul>
      </HoverCardContent>
    </HoverCard>
  );
}
