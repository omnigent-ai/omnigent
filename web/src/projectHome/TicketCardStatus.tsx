import {
  BadgeCheckIcon,
  CirclePauseIcon,
  HourglassIcon,
  MessageCircleQuestionMarkIcon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { getCurrentUserId } from "@/lib/identity";
import { relativeTime } from "@/lib/relativeTime";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { cn } from "@/lib/utils";
import { useProjectRecord } from "./useProjectAgentSession";
import { InstantTooltip } from "./TicketControls";
import { useTicketActions } from "./useProjectTickets";
import {
  routerLabel,
  ticketStalled,
  untilLabel,
  waitTooLong,
  wakeRouterComment,
} from "./ticketStall";
import { needsWhom } from "./ticketWaitingOn";

type ProjectTicketWait = NonNullable<ProjectTicket["wait"]>;

/** What a wait is for, as its icon shows: a person's answer, a sign-off, or time. */
type WaitIcon = "question" | "sign_off" | "time";

/**
 * What the mark after a card's number says: `attention` when a person other than the viewer
 * has to act, `waiting` for a quiet, expected wait.
 */
export interface WaitMark {
  kind: "attention" | "waiting";
  label: string;
  detail: string;
  icon: WaitIcon;
}

/** Stuck work: it counts toward the stalled chip and offers Wake the Lead. */
interface StuckStatus {
  kind: "stalled" | "long_wait";
  label: string;
  detail: string;
  idleFor: string;
  waitingOn?: string;
}

/** What a card's status says: stuck, else what it waits on. */
export type CardStatus = StuckStatus | WaitMark;

const WAIT_ICONS: Record<ProjectTicketWait["kind"], WaitIcon> = {
  person: "question",
  sign_off: "sign_off",
  until: "time",
  land: "time",
};

/** What the wait is for, as the card names it, and why it usually takes a while. */
function waitText(
  ticket: ProjectTicket,
  viewer: string | null,
): { label: string; detail: string } | null {
  const wait = ticket.wait;
  if (!wait) return null;
  if (wait.kind === "person") {
    const whom = needsWhom(ticket.waiting_on, viewer);
    const named = whom?.kind === "other" && whom.title.startsWith("Waiting on");
    const label =
      whom?.kind === "you" ? "Waiting on you" : named ? whom.title : "Waiting on a person";
    return { label, detail: "It picks up once they answer on the ticket." };
  }
  if (wait.kind === "until") return untilLabel(wait.on[0] ?? "");
  if (wait.kind === "sign_off")
    return {
      label: `Waiting on ${wait.on.join(", ")}`,
      detail: "Reviewed and approved; it lands once a person adds the sign-off.",
    };
  return {
    label: "Waiting to land",
    detail: "Approved and verified; it lands in turn, often after other tickets.",
  };
}

/** What the card waits on, at any age; null when nothing is, or the "Needs you" hand says it. */
export function cardWait(
  ticket: ProjectTicket,
  nowMs: number,
  viewer: string | null,
): WaitMark | null {
  const wait = ticket.wait;
  const text = waitText(ticket, viewer);
  const whom = needsWhom(ticket.waiting_on, viewer);
  if (wait && text) {
    // The card's hand already says it needs the viewer; an answered ask needs no one.
    if (wait.kind === "person" && (whom === null || whom?.kind === "you")) return null;
    const idleFor = wait.since !== undefined ? relativeTime(wait.since * 1000, nowMs) : "";
    const detail =
      idleFor && idleFor !== "now" ? `${text.detail} Waiting ${idleFor} so far.` : text.detail;
    const personActs = wait.kind === "person" || wait.kind === "sign_off";
    return {
      kind: personActs ? "attention" : "waiting",
      label: text.label,
      detail,
      icon: WAIT_ICONS[wait.kind],
    };
  }
  // A stage that isn't started or is finished has no wait, but its open ask still waits on
  // a person.
  if (whom !== null && whom?.kind !== "you" && hasOpenAsk(ticket))
    return {
      kind: "attention",
      label: whom?.title ?? "Needs response",
      detail: "It picks up once they answer on the ticket.",
      icon: "question",
    };
  return null;
}

export function cardStatus(
  ticket: ProjectTicket,
  nowMs: number,
  viewer: string | null,
): CardStatus | null {
  const wait = ticket.wait;
  const text = waitText(ticket, viewer);
  if (wait && text && waitTooLong(ticket, nowMs)) {
    const idleFor = wait.since !== undefined ? relativeTime(wait.since * 1000, nowMs) : "";
    return {
      kind: "long_wait",
      label: `${text.label} · for ${idleFor}`,
      detail: `Nothing has moved for ${idleFor}, longer than this usually takes.`,
      idleFor,
      waitingOn: text.label,
    };
  }
  const mark = cardWait(ticket, nowMs, viewer);
  if (mark || wait) return mark;
  if (!ticket.stall || !ticketStalled(ticket, nowMs)) return null;
  const idleFor = relativeTime(ticket.stall.idle_since * 1000, nowMs);
  return {
    kind: "stalled",
    label: `Stalled · no one on this for ${idleFor}`,
    detail: `No agent is running and nothing has changed for ${idleFor}.`,
    idleFor,
  };
}

function stuckStatus(ticket: ProjectTicket, nowMs: number): StuckStatus | null {
  const status = cardStatus(ticket, nowMs, getCurrentUserId());
  return status?.kind === "stalled" || status?.kind === "long_wait" ? status : null;
}

function hasOpenAsk(ticket: ProjectTicket): boolean {
  return (ticket.labels ?? []).some((label) => label.key === "needs-human");
}

/** Holds the card footer's room for the stuck mark, which is drawn over it. */
export function TicketCardStatusSpace({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  if (!stuckStatus(ticket, nowMs)) return null;
  // Width only: the icon is drawn over the row, so the row and card keep their height.
  return <span aria-hidden className="h-0 w-6 shrink-0" />;
}

// Muted toward the text colour, so it reads as yellow without shouting, in both themes.
const ATTENTION_ICON_CLASS = "text-[color-mix(in_srgb,var(--warning)_70%,var(--foreground))]";

/**
 * The mark after a card's number: muted yellow when a person other than the viewer has to
 * act, grey for an expected wait. Its tooltip says what it waits on and why.
 */
export function TicketWaitMark({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  const mark = cardWait(ticket, nowMs, getCurrentUserId());
  if (!mark) return null;
  const Icon =
    mark.icon === "question"
      ? MessageCircleQuestionMarkIcon
      : mark.icon === "sign_off"
        ? BadgeCheckIcon
        : HourglassIcon;
  return (
    <InstantTooltip
      content={
        <span className="flex flex-col gap-0.5">
          <span className="font-medium">{mark.label}</span>
          <span className="text-muted-foreground">{mark.detail}</span>
        </span>
      }
    >
      <span
        role="img"
        tabIndex={0}
        aria-label={`${mark.label}. ${mark.detail}`}
        data-testid={mark.kind === "attention" ? "ticket-waiting-on-person" : "ticket-waiting"}
        data-status={mark.kind}
        className={cn(
          "inline-flex size-5 shrink-0 items-center justify-center rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring",
          mark.kind === "attention" ? ATTENTION_ICON_CLASS : "text-muted-foreground",
        )}
      >
        <Icon aria-hidden className={mark.icon === "time" ? "size-3.5" : "size-4"} />
      </span>
    </InstantTooltip>
  );
}

const HOVER_CLOSE_MS = 150;

/**
 * A small outlined amber icon in the card's footer when the work stalled or a wait ran too
 * long. Hovering, or tapping on a phone, opens the reason and Wake the Lead, which posts the
 * viewer's comment @mentioning the router.
 */
export function TicketCardStatus({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  const status = stuckStatus(ticket, nowMs);
  if (!status) return null;
  return <StatusPopover ticket={ticket} status={status} />;
}

function StatusPopover({ ticket, status }: { ticket: ProjectTicket; status: StuckStatus }) {
  const [open, setOpen] = useState(false);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => clearTimeout(closeTimer.current ?? undefined), []);
  const hover = {
    onMouseEnter: () => {
      clearTimeout(closeTimer.current ?? undefined);
      setOpen(true);
    },
    onMouseLeave: () => {
      closeTimer.current = setTimeout(() => setOpen(false), HOVER_CLOSE_MS);
    },
  };
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          {...hover}
          data-testid="ticket-stalled"
          data-status={status.kind}
          aria-label={status.label}
          className={cn(
            // A 40px touch area around the 24px icon, without moving anything.
            "relative inline-flex size-6 shrink-0 items-center justify-center rounded-full outline-none after:absolute after:-inset-2 after:content-[''] focus-visible:ring-2 focus-visible:ring-ring pointer-fine:after:hidden",
            "bg-amber-500/15 text-amber-700 ring-1 ring-amber-600/50 ring-inset hover:bg-amber-500/25 dark:text-amber-300 dark:ring-amber-400/50",
          )}
        >
          {status.kind === "stalled" ? (
            <CirclePauseIcon aria-hidden className="size-4" />
          ) : (
            <HourglassIcon aria-hidden className="size-3.5" />
          )}
        </button>
      </PopoverTrigger>
      <PopoverContent
        {...hover}
        align="end"
        side="top"
        className="w-64"
        data-testid="ticket-status-popover"
        onOpenAutoFocus={(event) => event.preventDefault()}
      >
        <StuckDetail ticket={ticket} status={status} />
      </PopoverContent>
    </Popover>
  );
}

function StuckDetail({ ticket, status }: { ticket: ProjectTicket; status: StuckStatus }) {
  const { comment } = useTicketActions(ticket.project_id);
  // The board page already loads this record, so the popover adds no request.
  const router = useProjectRecord(ticket.project_id).data?.router?.name || "Lead";
  const who = routerLabel(router);
  return (
    <div className="space-y-2 text-sm">
      <div className="space-y-1">
        <p className="font-medium text-amber-800 dark:text-amber-300">{status.label}</p>
        <p className="text-muted-foreground">{status.detail}</p>
      </div>
      <Button
        size="sm"
        variant="outline"
        className="w-full"
        loading={comment.isPending}
        title={`Ask ${who} to find out why and get this moving`}
        onClick={() =>
          comment.mutate({
            id: ticket.id,
            body: {
              text: wakeRouterComment(router, status.idleFor, status.waitingOn),
              kind: "comment",
            },
          })
        }
      >
        Wake {who}
      </Button>
      {comment.isError && (
        <p role="alert" className="text-xs text-destructive">
          Couldn't wake {who}: {comment.error.message}
        </p>
      )}
    </div>
  );
}
