import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { InstantTooltip } from "./TicketControls";
import { sessionAgentIdentity, type SessionAgentIdentity } from "@/lib/sessionAgentIdentity";
import { cn } from "@/lib/utils";
// Stacked orbs overlap by half, and every layer is opaque so no orb shows through another.
// Dark themes' card color is translucent glass, so the orbs use the palette's solid card color.
const ORB_CLASS =
  "relative inline-flex size-6 shrink-0 items-center justify-center rounded-full border border-border bg-card-solid shadow-xs ring-2 ring-card-solid";
/** The most orbs a card draws, counting the "+N" that folds in the rest. */
export const MAX_AGENT_ORBS = 3;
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

/** How many orbs the card draws: one each for up to three, else two and a "+N" for the rest. */
export function stackedOrbCount(orbs: number, hasMore = false) {
  if (!orbs) return 0;
  if (orbs <= MAX_AGENT_ORBS && !hasMore) return orbs;
  return Math.min(orbs, MAX_AGENT_ORBS - 1) + 1;
}

/**
 * The fold orb's text: how many more, or a bare "+" when the server cut the list short, since
 * no count it could show would be the real one.
 */
export function foldOrbLabel(hidden: number, others: boolean) {
  return others || hidden < 1 ? "+" : `+${hidden}`;
}

/** The stack's one name: everyone involved, for screen readers and the tooltip. */
export function involvedLabel(names: string[], others: boolean) {
  return `Involved: ${names.join(", ")}${others ? ", and others" : ""}`;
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

/**
 * Who has worked on the ticket, as one stack with one tooltip: hovering or focusing anywhere on
 * it lists everyone, so no one has to point at each orb in turn.
 */
export function TicketAgentIcons({
  ticket,
  className,
}: {
  ticket: ProjectTicket;
  className?: string;
}) {
  const orbs = [...ticketAgentOrbs(ticket.agents ?? [])];
  if (!orbs.length) return null;
  const others = ticket.agents_has_more === true;
  const folds = orbs.length > MAX_AGENT_ORBS || others;
  const shown = folds ? stackedOrbCount(orbs.length, others) - 1 : orbs.length;
  const hidden = orbs.length - shown;
  const names = orbs.map(([key, orb]) => ({ key, name: orbName(orb) }));
  return (
    <InstantTooltip
      content={
        <span className="flex flex-col gap-0.5">
          <span className="text-muted-foreground">Involved</span>
          {names.map(({ key, name }) => (
            <span key={key} className="font-medium">
              {name}
            </span>
          ))}
          {others && <span className="text-muted-foreground">and others</span>}
        </span>
      }
    >
      <span
        role="img"
        tabIndex={0}
        aria-label={involvedLabel(
          names.map(({ name }) => name),
          others,
        )}
        data-testid="ticket-agents"
        className={cn(
          "z-10 flex -space-x-3 rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring",
          className,
        )}
      >
        {orbs.slice(0, shown).map(([key, orb]) => (
          <span key={key} className={ORB_CLASS}>
            {"persona" in orb ? (
              <PersonaAvatar name={orb.persona} size="sm" />
            ) : (
              <ComposerAgentIcon agent={orb.agent} className="size-4" />
            )}
          </span>
        ))}
        {folds && (
          <span
            className={cn(ORB_CLASS, "text-[11px] font-medium text-muted-foreground tabular-nums")}
          >
            {foldOrbLabel(hidden, others)}
          </span>
        )}
      </span>
    </InstantTooltip>
  );
}
