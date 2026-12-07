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
 * What a card's status mark says. `attention`: a person other than the viewer has to act.
 * `waiting`: a quiet, expected wait. `stalled` and `long_wait` are stuck: they count toward
 * the stalled chip and offer Wake the Lead.
 */
export type CardStatus =
  | {
      kind: "stalled" | "long_wait";
      label: string;
      detail: string;
      idleFor: string;
      waitingOn?: string;
      icon?: WaitIcon;
    }
  | { kind: "attention" | "waiting"; label: string; detail: string; icon: WaitIcon };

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

export function cardStatus(
  ticket: ProjectTicket,
  nowMs: number,
  viewer: string | null,
): CardStatus | null {
  const wait = ticket.wait;
  const text = waitText(ticket, viewer);
  const whom = needsWhom(ticket.waiting_on, viewer);
  if (wait && text) {
    const idleFor = wait.since !== undefined ? relativeTime(wait.since * 1000, nowMs) : "";
    if (waitTooLong(ticket, nowMs))
      return {
        kind: "long_wait",
        label: `${text.label} · for ${idleFor}`,
        detail: `Nothing has moved for ${idleFor}, longer than this usually takes.`,
        idleFor,
        waitingOn: text.label,
        icon: WAIT_ICONS[wait.kind],
      };
    // The card's hand already says it needs the viewer; an answered ask needs no one.
    if (wait.kind === "person" && (whom === null || whom?.kind === "you")) return null;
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
  if (!ticket.stall || !ticketStalled(ticket, nowMs)) return null;
  const idleFor = relativeTime(ticket.stall.idle_since * 1000, nowMs);
  return {
    kind: "stalled",
    label: `Stalled · no one on this for ${idleFor}`,
    detail: `No agent is running and nothing has changed for ${idleFor}.`,
    idleFor,
  };
}

function hasOpenAsk(ticket: ProjectTicket): boolean {
  return (ticket.labels ?? []).some((label) => label.key === "needs-human");
}

/** Holds the room on the card's first line for the status mark, which is drawn over it. */
export function TicketCardStatusSpace({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  if (!cardStatus(ticket, nowMs, getCurrentUserId())) return null;
  return <span aria-hidden className="size-6 shrink-0" />;
}

const HOVER_CLOSE_MS = 150;

/**
 * A small mark on the card's first line, by its number: solid yellow when a person other
 * than the viewer has to act, outlined amber when the work stalled or a wait ran too long,
 * muted for an expected wait. Hovering, or tapping on a phone, opens the reason, and for
 * stuck work Wake the Lead, which posts the viewer's comment @mentioning the router.
 */
export function TicketCardStatus({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  const status = cardStatus(ticket, nowMs, getCurrentUserId());
  if (!status) return null;
  return <StatusPopover ticket={ticket} status={status} />;
}

function StatusPopover({ ticket, status }: { ticket: ProjectTicket; status: CardStatus }) {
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
  const stuck = status.kind === "stalled" || status.kind === "long_wait";
  const Icon =
    status.kind === "stalled"
      ? CirclePauseIcon
      : status.icon === "question"
        ? MessageCircleQuestionMarkIcon
        : status.icon === "sign_off"
          ? BadgeCheckIcon
          : HourglassIcon;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          {...hover}
          data-testid={
            stuck
              ? "ticket-stalled"
              : status.kind === "attention"
                ? "ticket-waiting-on-person"
                : "ticket-waiting"
          }
          data-status={status.kind}
          aria-label={status.label}
          className={cn(
            // A 40px touch area around the 24px icon, without moving anything.
            "relative inline-flex size-6 shrink-0 items-center justify-center rounded-full outline-none after:absolute after:-inset-2 after:content-[''] focus-visible:ring-2 focus-visible:ring-ring pointer-fine:after:hidden",
            stuck
              ? "bg-amber-500/15 text-amber-700 ring-1 ring-amber-600/50 ring-inset hover:bg-amber-500/25 dark:text-amber-300 dark:ring-amber-400/50"
              : status.kind === "attention"
                ? "bg-warning text-stone-950 hover:bg-warning/85"
                : "text-muted-foreground hover:bg-muted",
          )}
        >
          <Icon aria-hidden className={status.icon === "time" ? "size-3.5" : "size-4"} />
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
        {status.kind === "stalled" || status.kind === "long_wait" ? (
          <StuckDetail ticket={ticket} status={status} />
        ) : (
          <div className="space-y-1 text-sm">
            <p className="font-medium">{status.label}</p>
            <p className="text-muted-foreground">{status.detail}</p>
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}

function StuckDetail({
  ticket,
  status,
}: {
  ticket: ProjectTicket;
  status: Extract<CardStatus, { kind: "stalled" | "long_wait" }>;
}) {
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
