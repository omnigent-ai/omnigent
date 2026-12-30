import {
  createContext,
  memo,
  useContext,
  useEffect,
  useLayoutEffect,
  useId,
  useRef,
  useMemo,
  useState,
  type ComponentProps,
  type Dispatch,
  type MouseEvent,
  type ReactNode,
  type SetStateAction,
} from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";
import { useDraggable } from "@dnd-kit/core";
import { HandIcon, MessageSquareIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Link, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import type { FactoryWorkRules, Ticket, TicketLabel } from "@/lib/factoryApi";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import {
  TicketCardActivity,
  TicketCardAgents,
  TicketCardStall,
  TicketCardStatusLine,
  TicketCardPromptWait,
  useCardStatus,
  useCardLinkMetadata,
} from "./FactoryTicketCardStatus";
import { askAttentionText, askNeedsViewer } from "./factoryTicketDecision";
import { FactoryAvatar } from "./FactoryAvatar";
import { CARD_TOOLTIP_GUARDS, TicketLabelChips } from "./FactoryTicketLabelControls";
import { FactoryTicketNumberLabel } from "./FactoryTicketNumber";
import {
  isTicketPriority,
  TicketPriorityIcon,
  TICKET_PRIORITY_NAMES,
} from "./FactoryTicketPriority";
import { NEEDS_HUMAN_LABEL, labelWithKindName, personName } from "./factoryTicketLabels";
import { fitTicketLabels, TICKET_LABEL_MAX_WIDTH_RATIO } from "./factoryTicketLabelFit";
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
  /** Names each kind label by its id in the work rules. */
  kinds?: FactoryWorkRules["kinds"];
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

function createTicketCardRelations() {
  return createStore<TicketCardRelations>((set) => ({
    hovered: null,
    focused: null,
    setHovered: (update) =>
      set((state) => {
        const hovered = typeof update === "function" ? update(state.hovered) : update;
        return hovered === state.hovered ? state : { hovered };
      }),
    setFocused: (update) =>
      set((state) => {
        const focused = typeof update === "function" ? update(state.focused) : update;
        return focused === state.focused ? state : { focused };
      }),
  }));
}

type TicketCardRelationsStore = ReturnType<typeof createTicketCardRelations>;
const TicketCardRelationsContext = createContext<TicketCardRelationsStore | null>(null);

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
  const [relations] = useState(createTicketCardRelations);
  return (
    <TicketCardRelationsContext.Provider value={relations}>
      {children}
    </TicketCardRelationsContext.Provider>
  );
}

/** A lane or grouped cell's cards, with presentation shared by every board view. */
export const TicketCards = memo(function TicketCards({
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
  kinds,
}: TicketCardsProps) {
  const sharedRelations = useContext(TicketCardRelationsContext);
  const [localRelations] = useState(createTicketCardRelations);
  const relations = sharedRelations ?? localRelations;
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
          kinds,
          selected: ticket.id === selectedTicketId,
        };
        return (
          <li key={ticket.id}>
            <RelatedTicketCard
              {...card}
              relations={relations}
              draggable={draggable}
              held={dragHeld}
              suppressClick={suppressClick}
            />
          </li>
        );
      })}
    </ul>
  );
});

// A relation change only wakes the cards whose highlight changes, across all stage lanes.
const RelatedTicketCard = memo(function RelatedTicketCard({
  relations,
  draggable,
  held,
  suppressClick,
  ...card
}: TicketCardProps & {
  relations: TicketCardRelationsStore;
  draggable: boolean;
  held: boolean;
  suppressClick?: () => boolean;
}) {
  const related = useStore(relations, ({ hovered, focused }) => {
    const active = hovered ?? focused;
    return (
      active !== null &&
      active.id !== card.ticket.id &&
      (active.relatedIds.has(card.ticket.id) ||
        card.ticket.related_ids?.includes(active.id) === true)
    );
  });
  const { setHovered, setFocused } = relations.getState();
  const props = { ...card, related, onHover: setHovered, onFocus: setFocused };
  return draggable ? (
    <DraggableTicketCard {...props} held={held} suppressClick={suppressClick} />
  ) : (
    <TicketCard {...props} />
  );
});

/** A card an Editor drags to another lane; it keeps its link, and a drop doesn't open it. */
const DraggableTicketCard = memo(function DraggableTicketCard({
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
  const linkProps = useMemo(
    () => ({
      ...listeners,
      draggable: false,
      onClick: (event: MouseEvent<HTMLAnchorElement>) => {
        if (suppressClick?.()) event.preventDefault();
      },
    }),
    [listeners, suppressClick],
  );
  return (
    <TicketCard
      {...card}
      linkRef={setNodeRef}
      // Listeners only: the card keeps its link semantics rather than dnd-kit's button role.
      linkProps={linkProps}
      dragging={isDragging}
    />
  );
});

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
  /** The drag overlay's copy: its chips and agents take no pointer, so they show no tooltip. */
  dragPreview?: boolean;
  kinds?: FactoryWorkRules["kinds"];
}

/** A compact board card using only data already included in the ticket list response. */
export const TicketCard = memo(function TicketCard({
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
  dragPreview = false,
  kinds,
}: TicketCardProps) {
  const [searchParams] = useSearchParams();
  const overlayLinkProps = dragPreview
    ? undefined
    : { ...linkProps, to: projectTicketPanelSearch(ticket.id, searchParams) };
  const descriptionId = useId();
  const metadataId = (part: string) => `${descriptionId}-${part}`;
  const statusContext = useCardStatus();
  const needsYou = statusContext.enabled && askNeedsViewer(ticket.ask, statusContext.viewerId);
  const chipAsk = statusContext.enabled ? ticket.ask : undefined;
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
    <div
      data-slot="ticket-card"
      onMouseEnter={() => onHover?.(relationOf(ticket))}
      onMouseLeave={() => onHover?.(releasing(ticket.id))}
      onFocus={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) onFocus?.(relationOf(ticket));
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) onFocus?.(releasing(ticket.id));
      }}
      className={cn(
        "pointer-events-none relative isolate flex flex-col gap-2 rounded-xl border bg-card p-3 text-left shadow-xs transition-colors",
        "[&_button]:pointer-events-auto [&_button]:relative [&_button]:z-10",
        "hover:border-primary/60 hover:bg-primary/5 hover:ring-2 hover:ring-primary/15",
        "has-[>a:focus-visible]:border-primary/60 has-[>a:focus-visible]:bg-primary/5",
        related && "border-muted-foreground/50 bg-muted/30",
        cancelled && "bg-muted/40 text-muted-foreground",
        selected && "border-muted-foreground/50 bg-muted ring-1 ring-muted-foreground/20",
        needsYou &&
          "border-brand-accent/60! bg-brand-accent/5! ring-1 ring-brand-accent/15 has-[>a:focus-visible]:border-primary/60! has-[>a:focus-visible]:bg-primary/5!",
        dragging && "opacity-40",
      )}
    >
      <TicketCardLink
        {...linkProps}
        ticket={ticket}
        activityMark={!needsYou}
        linkRef={linkRef}
        to={projectTicketPanelSearch(ticket.id, searchParams)}
        aria-label={ticket.title}
        descriptionId={descriptionId}
        descriptionParts={[
          ticket.number != null && "number",
          Boolean(ticket.owner_id) && "owner",
          isTicketPriority(ticket.priority) && ticket.priority !== 0 && "priority",
          cancelled && "cancelled",
          chipAsk && "ask",
          ticket.labels.some((label) => label.key === "kind") && "kind",
          !chipAsk && ticket.labels.some((label) => label.key === NEEDS_HUMAN_LABEL) && "needs",
          ticket.labels.some((label) => label.key !== "kind" && label.key !== NEEDS_HUMAN_LABEL) &&
            "labels",
          "updated",
          (ticket.comment_count > 0 || unread) && "comments",
        ].filter((part): part is string => typeof part === "string")}
        aria-current={selected ? "true" : undefined}
        data-testid="factory-ticket-card"
        data-ticket-id={ticket.id}
        data-cancelled={cancelled ? "" : undefined}
        data-related-highlight={related || undefined}
        className="pointer-events-auto absolute inset-0 rounded-xl outline-none focus-visible:ring-2 focus-visible:ring-ring"
      />
      <span className="flex items-center justify-between gap-2" data-slot="ticket-card-header">
        <span id={metadataId("number")} className="contents">
          <FactoryTicketNumberLabel number={ticket.number} />
        </span>
        {isTicketPriority(ticket.priority) && ticket.priority !== 0 && (
          <span id={metadataId("priority")} className="inline-flex">
            <span className="sr-only">Priority: {TICKET_PRIORITY_NAMES[ticket.priority]}</span>
            <TicketPriorityIcon priority={ticket.priority} />
          </span>
        )}
        <span id={metadataId("activity")} className="ml-auto inline-flex">
          {!needsYou && <TicketCardActivity status={ticket.card_status} />}
        </span>
      </span>
      <span className="flex items-start gap-2">
        <span
          aria-hidden
          className={cn(
            "min-w-0 flex-1 line-clamp-2 font-medium leading-snug break-words",
            cancelled && "line-through decoration-muted-foreground/60",
          )}
        >
          {ticket.title}
        </span>
        <span id={metadataId("cancelled")} className="sr-only">
          {cancelled && "Cancelled"}
        </span>
      </span>
      <span id={metadataId("ask")} className="contents">
        {chipAsk && (
          <AskAttentionMark ask={chipAsk} viewerId={statusContext.viewerId} needsYou={needsYou} />
        )}
      </span>
      <span id={metadataId("status")} className="contents">
        <TicketCardStatusLine
          status={ticket.card_status}
          ask={ticket.ask}
          // The attention badge already names the question's audience on every pointer type.
          waitChip={chipAsk ? "shown" : undefined}
        />
      </span>
      <span id={metadataId("prompt")} className="contents">
        <TicketCardPromptWait status={ticket.card_status} ask={ticket.ask} />
      </span>
      <TicketCardChips
        ticket={ticket}
        kinds={kinds}
        askShown={Boolean(chipAsk)}
        descriptionId={descriptionId}
        chipLinkProps={overlayLinkProps}
      />
      <TicketCardStall
        ticketId={ticket.id}
        status={ticket.card_status}
        descriptionId={metadataId("stall")}
      />
      {/* On a narrow card, the agents and working line wrap below the time and owner. */}
      <span className="flex min-w-0 flex-wrap items-center justify-between gap-x-2 gap-y-1 text-xs text-muted-foreground">
        <span className="flex shrink-0 items-center gap-2">
          <span id={metadataId("updated")} className="shrink-0 whitespace-nowrap">
            <SessionUpdatedLabel updatedAt={ticket.updated_at} />
          </span>
          {ticket.owner_id && (
            <span id={metadataId("owner")} className="shrink-0" data-slot="ticket-card-owner">
              <TicketOwner ownerId={ticket.owner_id} />
            </span>
          )}
        </span>
        <span className="ml-auto flex min-w-0 items-center justify-end gap-2">
          <span id={metadataId("agents")} className="contents">
            <TicketCardAgents
              status={ticket.card_status}
              ask={ticket.ask}
              activityMark={!needsYou}
              linkProps={overlayLinkProps}
            />
          </span>
          {(ticket.comment_count > 0 || unread) && (
            <span
              id={metadataId("comments")}
              data-testid="factory-card-comments"
              data-unread={unread || undefined}
              // New activity shows only on the comment count, in the theme's accent.
              className={cn(
                "flex shrink-0 items-center gap-1 tabular-nums",
                unread && "font-semibold text-brand-accent",
              )}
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
              {unread && (
                <span className="sr-only">{ticket.comment_count > 0 ? ", Unread" : "Unread"}</span>
              )}
            </span>
          )}
        </span>
      </span>
    </div>
  );
});

/** Only the link subscribes to the clock that ages its native hover summary. */
function TicketCardLink({
  ticket,
  activityMark,
  linkRef,
  descriptionId,
  descriptionParts,
  ...props
}: Omit<ComponentProps<typeof Link>, "ref" | "title"> & {
  ticket: Ticket;
  activityMark: boolean;
  linkRef: TicketCardProps["linkRef"];
  descriptionId: string;
  descriptionParts: string[];
}) {
  const { title, statusParts } = useCardLinkMetadata(
    ticket.owner_id,
    ticket.card_status,
    activityMark,
    ticket.ask,
  );
  return (
    <Link
      {...props}
      ref={linkRef}
      title={title}
      aria-describedby={[...descriptionParts, ...statusParts]
        .map((part) => `${descriptionId}-${part}`)
        .join(" ")}
    />
  );
}

/** Card metadata uses only the list row; detail label controls remain independent. */
function TicketCardChips({
  ticket,
  kinds,
  askShown,
  descriptionId,
  chipLinkProps,
}: {
  ticket: Ticket;
  kinds: FactoryWorkRules["kinds"] | undefined;
  askShown: boolean;
  descriptionId: string;
  chipLinkProps: TicketCardChipLinkProps | undefined;
}) {
  const labels = useMemo(() => {
    const kind = ticket.labels.find((label) => label.key === "kind");
    return [
      ...(kind ? [kind] : []),
      ...ticket.labels.filter((label) => label.key !== "kind" && label.key !== NEEDS_HUMAN_LABEL),
    ].map((label) => labelWithKindName(label, kinds));
  }, [ticket.labels, kinds]);
  const kind = labels[0]?.key === "kind" ? labels[0] : undefined;
  const labelCount = labels.length - (kind ? 1 : 0);
  const needsHuman = ticket.labels.find((label) => label.key === NEEDS_HUMAN_LABEL);
  if (!labels.length && (!needsHuman || askShown)) return null;
  return (
    <span className="flex min-w-0 flex-col gap-1.5" data-slot="ticket-card-chips">
      {kind && (
        <span id={`${descriptionId}-kind`} className="sr-only">
          Kind: {kind.value}
        </span>
      )}
      {!askShown && needsHuman && (
        <span id={`${descriptionId}-needs`} className="contents">
          <TicketLabelChips labels={[needsHuman]} ask={undefined} viewerId={null} />
          {needsHuman.value && <span className="sr-only">: {needsHuman.value}</span>}
        </span>
      )}
      {labelCount > 0 && (
        <span id={`${descriptionId}-labels`} className="sr-only">
          {labelCount} {labelCount === 1 ? "label" : "labels"}:{" "}
          {labels
            .filter((label) => label.key !== "kind")
            .map(ticketCardLabelText)
            .join(", ")}
        </span>
      )}
      {labels.length > 0 && (
        <TicketCardFittedLabels labels={labels} chipLinkProps={chipLinkProps} />
      )}
    </span>
  );
}

function ticketCardLabelText(label: TicketLabel) {
  return `${label.value ? `${label.key}: ${label.value}` : label.key}${label.retired ? " (retired)" : ""}`;
}

const LABEL_CHIP_CLASS = "h-6 min-w-0 shrink-0 text-xs";
const LABEL_OVERFLOW_CLASS =
  "inline-flex h-6 max-w-full shrink-0 items-center overflow-hidden whitespace-nowrap rounded-full border px-2 py-0.5 text-xs";

type TicketCardChipLinkProps = Pick<ComponentProps<typeof Link>, "to"> &
  NonNullable<TicketCardProps["linkProps"]>;

/** A label chip; with the card's link it also opens the ticket and shows its full text on hover. */
function TicketCardLabelChip({
  label,
  chipLinkProps,
}: {
  label: TicketLabel;
  chipLinkProps?: TicketCardChipLinkProps;
}) {
  const badge = (
    <Badge
      variant="secondary"
      className={cn(LABEL_CHIP_CLASS, chipLinkProps && "pointer-events-auto relative z-10")}
      style={{ maxWidth: `${TICKET_LABEL_MAX_WIDTH_RATIO * 100}%` }}
    >
      <span className="truncate">
        {label.key === "kind" ? (
          <>
            {label.value || label.key}
            {label.retired && " (retired)"}
          </>
        ) : (
          ticketCardLabelText(label)
        )}
      </span>
      {chipLinkProps && (
        <Link
          {...chipLinkProps}
          aria-hidden
          tabIndex={-1}
          className="pointer-events-auto absolute inset-0 z-10"
        />
      )}
    </Badge>
  );
  if (!chipLinkProps) return badge;
  return (
    <TooltipProvider delayDuration={0}>
      <Tooltip>
        <TooltipTrigger asChild>{badge}</TooltipTrigger>
        <TooltipContent
          {...CARD_TOOLTIP_GUARDS}
          className="max-w-72 whitespace-pre-wrap wrap-anywhere"
        >
          {ticketCardLabelText(label)}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

function TicketCardFittedLabels({
  labels,
  chipLinkProps,
}: {
  labels: TicketLabel[];
  chipLinkProps: TicketCardChipLinkProps | undefined;
}) {
  const rowRef = useRef<HTMLSpanElement>(null);
  const measureRef = useRef<HTMLSpanElement>(null);
  const [fit, setFit] = useState<{
    labels: TicketLabel[];
    count: number;
  } | null>(null);
  useLayoutEffect(() => {
    const row = rowRef.current;
    const measure = measureRef.current;
    if (!row || !measure) return;
    const chips = [...measure.querySelectorAll<HTMLElement>("[data-label-measure]")];
    const overflows = [...measure.querySelectorAll<HTMLElement>("[data-overflow-measure]")];
    let previous: number | undefined;
    function update() {
      const count = fitTicketLabels(
        chips.map((chip) => chip.firstElementChild!.getBoundingClientRect().width),
        row!.getBoundingClientRect().width,
        parseFloat(getComputedStyle(row!).columnGap) || 0,
        overflows.map((chip) => chip.getBoundingClientRect().width),
      );
      if (previous === count) return;
      previous = count;
      setFit({ labels, count });
    }
    update();
    const observer = new ResizeObserver(update);
    for (const element of [row, ...chips.map((chip) => chip.firstElementChild!), ...overflows])
      observer.observe(element);
    return () => observer.disconnect();
  }, [labels]);
  const count = fit?.labels === labels ? fit.count : labels.length;
  return (
    <span className="relative min-w-0">
      <span
        ref={rowRef}
        data-slot="ticket-card-label-rows"
        className="flex max-h-[3.375rem] min-w-0 flex-wrap items-center gap-1.5 overflow-hidden"
      >
        {labels.slice(0, count).map((label) => (
          <TicketCardLabelChip key={label.key} label={label} chipLinkProps={chipLinkProps} />
        ))}
        {count < labels.length && <TicketCardLabels labels={labels.slice(count)} />}
      </span>
      <span
        ref={measureRef}
        aria-hidden
        className="pointer-events-none invisible absolute inset-x-0 top-0 flex h-0 min-w-0 flex-wrap gap-1.5 overflow-hidden"
      >
        {labels.map((label) => (
          <span key={label.key} data-label-measure className="contents">
            <TicketCardLabelChip label={label} />
          </span>
        ))}
        {labels.map((label, index) => (
          <span key={label.key} data-overflow-measure className={LABEL_OVERFLOW_CLASS}>
            +{index + 1} {index === 0 ? "label" : "labels"}
          </span>
        ))}
      </span>
    </span>
  );
}

function TicketCardLabels({ labels }: { labels: TicketLabel[] }) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const openBeforePress = useRef(false);
  const openedByFocus = useRef(false);
  const contentId = useId();
  function leave(event: MouseEvent<HTMLElement>) {
    const next = event.relatedTarget;
    if (
      next instanceof Node &&
      (triggerRef.current?.contains(next) || document.getElementById(contentId)?.contains(next))
    )
      return;
    openedByFocus.current = false;
    setOpen(false);
  }
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        if (!next) openedByFocus.current = false;
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <button
          ref={triggerRef}
          aria-controls={contentId}
          type="button"
          {...CARD_TOOLTIP_GUARDS}
          onMouseEnter={() => setOpen(true)}
          onMouseLeave={leave}
          onFocus={() => {
            if (!open) openedByFocus.current = true;
            setOpen(true);
          }}
          onPointerDown={(event) => {
            event.stopPropagation();
            openBeforePress.current = open;
          }}
          // The first activation after focus keeps the newly opened list visible.
          onClick={(event) => {
            event.stopPropagation();
            event.preventDefault();
            setOpen(
              openedByFocus.current && open
                ? true
                : event.detail === 0
                  ? !open
                  : !openBeforePress.current,
            );
            openedByFocus.current = false;
          }}
          className={cn(
            LABEL_OVERFLOW_CLASS,
            "pointer-events-auto relative z-10 outline-none hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring",
          )}
        >
          +{labels.length} {labels.length === 1 ? "label" : "labels"}
        </button>
      </PopoverTrigger>
      <PopoverContent
        {...CARD_TOOLTIP_GUARDS}
        id={contentId}
        aria-label="Ticket labels"
        align="start"
        sideOffset={0}
        onMouseEnter={() => setOpen(true)}
        onMouseLeave={leave}
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        className="max-h-64 overflow-y-auto text-xs"
      >
        <ul className="space-y-1">
          {labels.map((label) => (
            <li key={label.key} className="whitespace-pre-wrap wrap-anywhere">
              {ticketCardLabelText(label)}
            </li>
          ))}
        </ul>
      </PopoverContent>
    </Popover>
  );
}

/** The ticket's owner, with its name included in the card's description. */
function TicketOwner({ ownerId }: { ownerId: string }) {
  const label = `Owner: ${personName(ownerId)}`;
  return (
    <>
      <FactoryAvatar name={personName(ownerId)} colorKey={ownerId} />
      <span className="sr-only">{label}</span>
    </>
  );
}

/** The open ticket ask, distinct from a linked session's runtime permission state. */
function AskAttentionMark({
  ask,
  viewerId,
  needsYou,
}: {
  ask: NonNullable<Ticket["ask"]>;
  viewerId: string | null;
  needsYou: boolean;
}) {
  const text = askAttentionText(ask, viewerId);
  return (
    <span
      role="img"
      aria-label={text}
      data-testid={needsYou ? "factory-card-needs-you" : "factory-card-waiting"}
      className={cn(
        "inline-flex max-w-full items-center gap-1.5 self-start rounded-md px-2 py-1 text-xs font-medium",
        needsYou
          ? "bg-brand-accent/15 text-brand-accent"
          : "bg-brand-accent/[0.06] text-foreground dark:bg-brand-accent/10",
      )}
    >
      <HandIcon aria-hidden className="size-3.5 shrink-0" />
      <span className="min-w-0 break-words">{text}</span>
    </span>
  );
}
