import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ComponentProps,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
import { useDraggable } from "@dnd-kit/core";
import { HandIcon, MessageSquareIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Link, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import type { Ticket } from "@/lib/factoryApi";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import {
  TicketCardActivity,
  TicketCardAgents,
  TicketCardStatusLine,
  useCardStatus,
} from "./FactoryTicketCardStatus";
import { askNeedsViewer } from "./factoryTicketDecision";
import { FactoryAvatar } from "./FactoryAvatar";
import { CARD_TOOLTIP_GUARDS, TicketLabelChips } from "./FactoryTicketLabelControls";
import { FactoryTicketNumberLabel } from "./FactoryTicketNumber";
import { NEEDS_HUMAN_LABEL, personName } from "./factoryTicketLabels";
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
  desktopPresentation?: boolean;
}

interface TicketRelation {
  id: string;
  relatedIds: ReadonlySet<string>;
}

type RelationSetter = Dispatch<SetStateAction<TicketRelation | null>>;

interface TicketCardRelations {
  hovered: TicketRelation | null;
  setHovered: RelationSetter;
  focused: TicketRelation | null;
  setFocused: RelationSetter;
}

const TicketCardRelationsContext = createContext<TicketCardRelations | null>(null);

function relationOf(ticket: Ticket): TicketRelation {
  return { id: ticket.id, relatedIds: new Set(ticket.related_ids ?? []) };
}

function releasing(ticketId: string) {
  return (current: TicketRelation | null) => (current?.id === ticketId ? null : current);
}

function refreshing(ticket: Ticket) {
  return (current: TicketRelation | null) =>
    current?.id === ticket.id ? relationOf(ticket) : current;
}

/** Shares hover and focus relations between cards in different stage lanes. */
export function TicketCardRelationsProvider({ children }: { children: ReactNode }) {
  const [hovered, setHovered] = useState<TicketRelation | null>(null);
  const [focused, setFocused] = useState<TicketRelation | null>(null);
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
  desktopPresentation = false,
}: TicketCardsProps) {
  const sharedRelations = useContext(TicketCardRelationsContext);
  const [localHovered, setLocalHovered] = useState<TicketRelation | null>(null);
  const [localFocused, setLocalFocused] = useState<TicketRelation | null>(null);
  const relations = sharedRelations ?? {
    hovered: localHovered,
    setHovered: setLocalHovered,
    focused: localFocused,
    setFocused: setLocalFocused,
  };
  const activeRelation = relations.hovered ?? relations.focused;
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
          desktopPresentation,
          selected: ticket.id === selectedTicketId,
          related:
            activeRelation !== null &&
            activeRelation.id !== ticket.id &&
            (activeRelation.relatedIds.has(ticket.id) ||
              ticket.related_ids?.includes(activeRelation.id) === true),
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
  onHover?: RelationSetter;
  onFocus?: RelationSetter;
  linkRef?: (element: HTMLElement | null) => void;
  linkProps?: Omit<
    ComponentProps<"a">,
    "ref" | "href" | "onMouseEnter" | "onMouseLeave" | "onFocus" | "onBlur"
  >;
  dragging?: boolean;
  desktopPresentation?: boolean;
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
  desktopPresentation = false,
}: TicketCardProps) {
  const [searchParams] = useSearchParams();
  const statusContext = useCardStatus();
  const numbered = ticket.number != null;
  // A question for the viewer shows once, as the hand mark, not also as a label chip.
  const needsYou = statusContext.enabled && askNeedsViewer(ticket.ask, statusContext.viewerId);
  const chipAsk = statusContext.enabled ? ticket.ask : undefined;
  const labels = needsYou
    ? ticket.labels.filter((label) => label.key !== NEEDS_HUMAN_LABEL)
    : ticket.labels;
  const commentLabel = `${ticket.comment_count} ${ticket.comment_count === 1 ? "comment" : "comments"}`;
  useEffect(() => {
    onHover?.(refreshing(ticket));
    onFocus?.(refreshing(ticket));
  }, [ticket, onHover, onFocus]);
  useEffect(() => {
    const ticketId = ticket.id;
    // Removed nodes receive no leave or blur event, so release their relation on unmount.
    return () => {
      onHover?.(releasing(ticketId));
      onFocus?.(releasing(ticketId));
    };
  }, [ticket.id, onHover, onFocus]);
  return (
    <Link
      {...linkProps}
      ref={linkRef}
      to={projectTicketPanelSearch(ticket.id, searchParams)}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-card"
      data-cancelled={cancelled ? "" : undefined}
      data-related-highlight={related || undefined}
      onMouseEnter={() => onHover?.(relationOf(ticket))}
      onMouseLeave={() => onHover?.(releasing(ticket.id))}
      onFocus={() => onFocus?.(relationOf(ticket))}
      onBlur={() => onFocus?.(releasing(ticket.id))}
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
        <span className="min-w-0 flex-1">
          <FactoryTicketNumberLabel number={ticket.number} className="mb-0.5" />
          <span
            className={cn(
              "line-clamp-2 font-medium leading-snug break-words",
              cancelled && "line-through decoration-muted-foreground/60",
            )}
          >
            {ticket.title}
          </span>
        </span>
        {cancelled && <span className="sr-only">Cancelled</span>}
        {/* Numbered cards drop the marks to the title's first line, below the number. */}
        {/* Needs you outranks session activity, so the corner shows one mark. */}
        {needsYou ? (
          <NeedsYouMark className={numbered ? "mt-4" : undefined} />
        ) : (
          <TicketCardActivity
            status={ticket.card_status}
            className={numbered ? "mt-5" : undefined}
          />
        )}
      </span>
      {labels.length > 0 && (
        <TicketLabelChips
          labels={labels}
          ask={chipAsk}
          viewerId={statusContext.viewerId}
          compact={desktopPresentation}
        />
      )}
      {ticket.latest_update && (
        <span className="line-clamp-1 text-sm text-muted-foreground">{ticket.latest_update}</span>
      )}
      <TicketCardStatusLine
        status={ticket.card_status}
        ask={ticket.ask}
        // The chip names the ask's audience, as the line would: phone chips always show it,
        // and compact ones do on coarse pointers.
        waitChip={
          chipAsk && labels.some((label) => label.key === NEEDS_HUMAN_LABEL)
            ? desktopPresentation
              ? "coarse"
              : "shown"
            : undefined
        }
      />
      <span className="flex min-w-0 items-center justify-between gap-2 text-xs text-muted-foreground">
        <span className="flex min-w-0 items-center gap-2">
          <span className="shrink-0 whitespace-nowrap">
            <SessionUpdatedLabel updatedAt={ticket.updated_at} />
          </span>
          {ticket.owner_id && <TicketOwner ownerId={ticket.owner_id} />}
        </span>
        <span className="flex shrink-0 items-center gap-2">
          <TicketCardAgents
            ticketId={ticket.id}
            status={ticket.card_status}
            activityMark={!needsYou}
          />
          {(ticket.comment_count > 0 || unread) && (
            <span
              data-testid="factory-card-comments"
              data-unread={unread || undefined}
              // New activity shows only on the comment count, in the theme's accent.
              className={cn(
                "flex shrink-0 items-center gap-1 tabular-nums",
                unread && "font-semibold text-brand-accent",
              )}
              title={ticket.comment_count > 0 ? commentLabel : undefined}
            >
              {desktopPresentation ? (
                <span className="relative inline-flex">
                  <MessageSquareIcon aria-hidden className="size-3.5" />
                  {unread && (
                    <span
                      aria-hidden
                      className="absolute -top-0.5 -right-0.5 size-1.5 rounded-full bg-brand-accent ring-2 ring-card-solid"
                    />
                  )}
                </span>
              ) : (
                unread && <span aria-hidden className="size-1.5 rounded-full bg-brand-accent" />
              )}
              {ticket.comment_count > 0 &&
                (desktopPresentation ? (
                  <>
                    <span aria-hidden>{ticket.comment_count}</span>
                    <span className="sr-only">{commentLabel}</span>
                  </>
                ) : (
                  commentLabel
                ))}
              {unread && <span className="sr-only">Unread</span>}
            </span>
          )}
        </span>
      </span>
    </Link>
  );
}

/** The ticket's owner, as a small avatar; the name is in its tooltip. */
function TicketOwner({ ownerId }: { ownerId: string }) {
  const label = `Owner: ${personName(ownerId)}`;
  return (
    <TooltipProvider delayDuration={0}>
      <Tooltip>
        <TooltipTrigger asChild>
          <FactoryAvatar name={personName(ownerId)} colorKey={ownerId} />
        </TooltipTrigger>
        <TooltipContent {...CARD_TOOLTIP_GUARDS}>{label}</TooltipContent>
      </Tooltip>
      <span className="sr-only">{label}</span>
    </TooltipProvider>
  );
}

/** The card's question waits on the viewer: the hand in the theme's accent, on a tint of it. */
function NeedsYouMark({ className }: { className?: string }) {
  return (
    <TooltipProvider delayDuration={0}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span
            role="img"
            aria-label="Needs your input"
            data-testid="factory-card-needs-you"
            className={cn(
              "inline-flex size-6 shrink-0 items-center justify-center gap-1 rounded-full bg-brand-accent/15 text-brand-accent pointer-coarse:w-auto pointer-coarse:px-2",
              className,
            )}
          >
            <HandIcon aria-hidden className="size-[15px]" />
            {/* Touch has no tooltip, so phones read the words beside the hand. */}
            <span className="hidden text-xs font-medium pointer-coarse:inline">Needs you</span>
          </span>
        </TooltipTrigger>
        <TooltipContent {...CARD_TOOLTIP_GUARDS}>Needs your input</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
