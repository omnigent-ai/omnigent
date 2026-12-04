import {
  createContext,
  useContext,
  useMemo,
  useState,
  type ComponentProps,
  type ReactNode,
} from "react";
import { useDraggable } from "@dnd-kit/core";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import type { Ticket } from "@/lib/factoryApi";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { FactoryAvatar } from "./FactoryAvatar";
import { TicketLabelChips } from "./FactoryTicketLabelControls";
import { personName } from "./factoryTicketLabels";
import { projectTicketPanelSearch } from "./projectHomeNavigation";

export interface TicketCardsProps {
  tickets: Ticket[];
  unread: string[];
  /** The lane is a cancelled end stage. */
  cancelled?: boolean;
  /** Each card can be dragged to another lane. */
  draggable?: boolean;
  dragHeld?: boolean;
  suppressClick?: () => boolean;
  selectedTicketId: string | null;
  emptyLabel: string;
  /** An action shown with the empty state, such as filing in the first stage. */
  emptyAction?: ReactNode;
}

interface TicketCardRelations {
  hovered: Ticket | null;
  setHovered: (ticket: Ticket | null) => void;
  focused: Ticket | null;
  setFocused: (ticket: Ticket | null) => void;
}

const TicketCardRelationsContext = createContext<TicketCardRelations | null>(null);

/** Shares hover and focus relations between cards in different stage lanes. */
export function TicketCardRelationsProvider({ children }: { children: ReactNode }) {
  const [hovered, setHovered] = useState<Ticket | null>(null);
  const [focused, setFocused] = useState<Ticket | null>(null);
  const relations = useMemo(
    () => ({ hovered, setHovered, focused, setFocused }),
    [hovered, focused],
  );
  return (
    <TicketCardRelationsContext.Provider value={relations}>
      {children}
    </TicketCardRelationsContext.Provider>
  );
}

/** A lane or grouped cell's cards, with presentation shared by every board view. */
export function TicketCards({
  tickets,
  unread,
  cancelled = false,
  draggable = false,
  dragHeld = false,
  suppressClick,
  selectedTicketId,
  emptyLabel,
  emptyAction,
}: TicketCardsProps) {
  const sharedRelations = useContext(TicketCardRelationsContext);
  const [localHovered, setLocalHovered] = useState<Ticket | null>(null);
  const [localFocused, setLocalFocused] = useState<Ticket | null>(null);
  const relations = sharedRelations ?? {
    hovered: localHovered,
    setHovered: setLocalHovered,
    focused: localFocused,
    setFocused: setLocalFocused,
  };
  const activeTicket = relations.hovered ?? relations.focused;
  if (tickets.length === 0) {
    return (
      <div className="flex flex-col items-start gap-1">
        <p className="px-1.5 py-2 text-sm text-muted-foreground">{emptyLabel}</p>
        {emptyAction}
      </div>
    );
  }
  return (
    <ul className="flex flex-col gap-3">
      {tickets.map((ticket) => {
        const card = {
          ticket,
          unread: unread.includes(ticket.id),
          cancelled,
          selected: ticket.id === selectedTicketId,
          related:
            activeTicket !== null &&
            activeTicket.id !== ticket.id &&
            (activeTicket.related_ids?.includes(ticket.id) === true ||
              ticket.related_ids?.includes(activeTicket.id) === true),
          onHover: relations.setHovered,
          onFocus: relations.setFocused,
        };
        return (
          <li key={ticket.id}>
            {draggable ? (
              <DraggableTicketCard {...card} held={dragHeld} suppressClick={suppressClick} />
            ) : (
              <TicketCard {...card} />
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** A card an Editor drags to another lane; it keeps its link, and a drop doesn't open it. */
function DraggableTicketCard({
  suppressClick,
  held = false,
  ...card
}: TicketCardProps & {
  /** Stays mounted but can't be picked up, so a move in flight keeps its focus. */
  held?: boolean;
  suppressClick?: () => boolean;
}) {
  const { setNodeRef, listeners, isDragging } = useDraggable({
    id: card.ticket.id,
    data: { ticket: card.ticket },
    disabled: held,
  });
  return (
    <TicketCard
      {...card}
      linkRef={setNodeRef}
      // Listeners only: the card keeps its link semantics rather than dnd-kit's button role.
      linkProps={{
        ...listeners,
        draggable: false,
        onClick: (event) => {
          if (suppressClick?.()) event.preventDefault();
        },
      }}
      dragging={isDragging}
    />
  );
}

export interface TicketCardProps {
  ticket: Ticket;
  unread: boolean;
  cancelled: boolean;
  selected: boolean;
  related?: boolean;
  onHover?: (ticket: Ticket | null) => void;
  onFocus?: (ticket: Ticket | null) => void;
  linkRef?: (element: HTMLElement | null) => void;
  linkProps?: Omit<ComponentProps<"a">, "ref" | "href">;
  dragging?: boolean;
}

/** A compact board card using only data already included in the ticket list response. */
export function TicketCard({
  ticket,
  unread,
  cancelled,
  selected,
  related = false,
  onHover,
  onFocus,
  linkRef,
  linkProps,
  dragging = false,
}: TicketCardProps) {
  return (
    <Link
      {...linkProps}
      ref={linkRef}
      to={projectTicketPanelSearch(ticket.id)}
      aria-label={`Open ticket: ${ticket.title}`}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-card"
      data-cancelled={cancelled ? "" : undefined}
      data-related-highlight={related || undefined}
      onMouseEnter={() => onHover?.(ticket)}
      onMouseLeave={() => onHover?.(null)}
      onFocus={() => onFocus?.(ticket)}
      onBlur={() => onFocus?.(null)}
      className={cn(
        "flex flex-col gap-2 rounded-xl border bg-card p-3 text-left shadow-xs outline-none transition-colors",
        "hover:border-primary/60 hover:bg-primary/5 hover:ring-2 hover:ring-primary/15",
        "focus-visible:border-primary/60 focus-visible:bg-primary/5 focus-visible:ring-2 focus-visible:ring-ring",
        related && "border-muted-foreground/50 bg-muted/30",
        cancelled && "bg-muted/40 text-muted-foreground",
        selected && "border-primary ring-1 ring-primary/20",
        dragging && "opacity-40",
      )}
    >
      <span className="flex items-start gap-2">
        <span
          className={cn(
            "line-clamp-2 min-w-0 flex-1 font-medium break-words",
            unread && "font-semibold",
            cancelled && "line-through decoration-muted-foreground/60",
          )}
        >
          {ticket.title}
        </span>
        {cancelled && <span className="sr-only">Cancelled</span>}
        {unread && (
          <span className="mt-1.5 size-2 shrink-0 rounded-full bg-primary">
            <span className="sr-only">Unread</span>
          </span>
        )}
      </span>
      {ticket.labels.length > 0 && (
        <TicketLabelChips labels={ticket.labels} ask={undefined} viewerId={null} />
      )}
      {ticket.latest_update && (
        <span className="line-clamp-1 text-sm text-muted-foreground">{ticket.latest_update}</span>
      )}
      <span className="flex min-w-0 items-center justify-between gap-2 text-xs text-muted-foreground">
        <span className="flex min-w-0 items-center gap-2">
          <SessionUpdatedLabel updatedAt={ticket.updated_at} />
          {ticket.requested_by && (
            <span
              className="flex min-w-0 items-center gap-1"
              title={`Requested by ${ticket.requested_by}`}
            >
              <FactoryAvatar
                name={personName(ticket.requested_by)}
                colorKey={ticket.requested_by}
              />
              <span className="truncate">{personName(ticket.requested_by)}</span>
            </span>
          )}
        </span>
        {ticket.comment_count > 0 && (
          <span className="shrink-0">
            {ticket.comment_count} {ticket.comment_count === 1 ? "comment" : "comments"}
          </span>
        )}
      </span>
    </Link>
  );
}
