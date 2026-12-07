import {
  BadgeCheckIcon,
  HandIcon,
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

/**
 * The one mark after a card's number: `you` when the ask is the viewer's, `blocked` when a
 * person other than the viewer has to act, `stuck` when the work stalled or a wait ran too long.
 * A blocked mark that also ran too long carries its `stuck` status, for Wake the Lead.
 */
export interface CardMark {
  kind: "you" | "blocked" | "stuck";
  icon: "hand" | "question" | "sign_off" | "hourglass";
  label: string;
  detail: string;
  stuck: StuckStatus | null;
}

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

/** The card's one mark, or null for an expected wait or nothing at all. */
export function cardMark(
  ticket: ProjectTicket,
  nowMs: number,
  viewer: string | null,
): CardMark | null {
  if (needsWhom(ticket.waiting_on, viewer)?.kind === "you")
    return {
      kind: "you",
      icon: "hand",
      label: "Needs your input",
      detail: "The ticket's question is for you. Answer it on the ticket.",
      stuck: null,
    };
  const status = cardStatus(ticket, nowMs, viewer);
  if (!status) return null;
  const blocked =
    status.kind === "attention"
      ? status
      : status.kind === "long_wait"
        ? cardWait(ticket, nowMs, viewer)
        : null;
  if (blocked?.kind === "attention")
    return {
      kind: "blocked",
      icon: blocked.icon === "sign_off" ? "sign_off" : "question",
      label: blocked.label,
      detail: blocked.detail,
      stuck: status.kind === "long_wait" ? status : null,
    };
  if (status.kind === "stalled" || status.kind === "long_wait")
    return {
      kind: "stuck",
      icon: "hourglass",
      label: status.label,
      detail: status.detail,
      stuck: status,
    };
  return null;
}

function hasOpenAsk(ticket: ProjectTicket): boolean {
  return (ticket.labels ?? []).some((label) => label.key === "needs-human");
}

const HOVER_CLOSE_MS = 150;

const MARK_STYLES: Record<CardMark["kind"], string> = {
  // The sidebar's highlight: a pale tint with the glyph in the accent.
  you: "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)]",
  // The same, in yellow; the glyph is darkened a little so it holds 3:1 on its tint.
  blocked:
    "bg-[color-mix(in_srgb,var(--warning)_18%,transparent)] text-[color-mix(in_srgb,var(--warning)_75%,var(--foreground))]",
  stuck: "bg-amber-500/15 text-amber-700 dark:text-amber-300",
};

const MARK_TEST_IDS: Record<CardMark["kind"], string> = {
  you: "needs-you",
  blocked: "ticket-waiting-on-person",
  stuck: "ticket-stalled",
};

/**
 * The card's one mark, after its number: what it needs and from whom. Hovering or focusing it
 * opens why; for stuck work the same panel offers Wake the Lead, reached with Enter.
 */
export function TicketCardMark({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  const mark = cardMark(ticket, nowMs, getCurrentUserId());
  if (!mark) return null;
  return <MarkPopover ticket={ticket} mark={mark} />;
}

function MarkPopover({ ticket, mark }: { ticket: ProjectTicket; mark: CardMark }) {
  const [open, setOpen] = useState(false);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const content = useRef<HTMLDivElement>(null);
  // Hover and focus show the panel; a press opens it with focus inside, for Wake the Lead.
  const pressed = useRef(false);
  const trigger = useRef<HTMLButtonElement>(null);
  // Closing returns focus to the mark; that focus mustn't open the panel again.
  const skipFocusOpen = useRef(false);
  // Only a panel that had focus hands it back to the mark; hovering past leaves focus alone.
  const returnFocus = useRef(false);
  useEffect(() => () => clearTimeout(closeTimer.current ?? undefined), []);
  const focusIsHere = () => {
    const active = document.activeElement;
    return active === trigger.current || (active !== null && !!content.current?.contains(active));
  };
  const show = () => {
    clearTimeout(closeTimer.current ?? undefined);
    setOpen(true);
  };
  const hideSoon = () => {
    closeTimer.current = setTimeout(() => {
      returnFocus.current = focusIsHere();
      setOpen(false);
    }, HOVER_CLOSE_MS);
  };
  const Icon =
    mark.icon === "hand"
      ? HandIcon
      : mark.icon === "question"
        ? MessageCircleQuestionMarkIcon
        : mark.icon === "sign_off"
          ? BadgeCheckIcon
          : HourglassIcon;
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          returnFocus.current = focusIsHere();
          pressed.current = false;
        }
        setOpen(next);
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          onMouseEnter={show}
          onMouseLeave={hideSoon}
          ref={trigger}
          onFocus={() => {
            if (skipFocusOpen.current) skipFocusOpen.current = false;
            else show();
          }}
          onBlur={(event) => {
            if (content.current?.contains(event.relatedTarget as Node | null)) return;
            returnFocus.current = false;
            setOpen(false);
          }}
          onClick={(event) => {
            // Already shown by hover or focus: keep it open and move into it.
            if (open && !pressed.current) {
              event.preventDefault();
              pressed.current = true;
              content.current?.querySelector<HTMLElement>("button")?.focus();
            } else pressed.current = true;
          }}
          data-testid={MARK_TEST_IDS[mark.kind]}
          data-status={mark.stuck ? `${mark.kind}-stuck` : mark.kind}
          aria-label={mark.stuck?.label ?? mark.label}
          className={cn(
            // A 40px touch area around the 24px mark, without moving anything; lifted to the
            // digits' centre, which sits high in the number's line.
            "relative inline-flex size-6 shrink-0 -translate-y-0.5 items-center justify-center rounded-full outline-none after:absolute after:-inset-2 after:content-[''] focus-visible:ring-2 focus-visible:ring-ring pointer-fine:after:hidden",
            MARK_STYLES[mark.kind],
          )}
        >
          <Icon
            aria-hidden
            className={cn(
              mark.icon === "hourglass" ? "size-3.5" : "size-[15px]",
              mark.icon === "hand" && "ticket-input-hand",
            )}
          />
        </button>
      </PopoverTrigger>
      <PopoverContent
        onMouseEnter={show}
        onMouseLeave={hideSoon}
        align="start"
        side="top"
        className="w-64"
        data-testid="ticket-status-popover"
        onOpenAutoFocus={(event) => {
          if (!pressed.current) event.preventDefault();
        }}
        onCloseAutoFocus={(event) => {
          if (!returnFocus.current) {
            event.preventDefault();
            return;
          }
          // Focus on the mark already fires no focus event, so there's nothing to skip.
          if (document.activeElement === trigger.current) return;
          skipFocusOpen.current = true;
          // The mark gets focus right after this; a right or middle click elsewhere skips that,
          // and the next Tab onto the mark must still open it.
          queueMicrotask(() => {
            skipFocusOpen.current = false;
          });
        }}
      >
        {/* The shared popover doesn't pass a ref through, so the panel's body holds it. */}
        <div ref={content}>
          {mark.stuck ? (
            <StuckDetail ticket={ticket} status={mark.stuck} />
          ) : (
            <div className="space-y-1 text-sm">
              <p className="font-medium">{mark.label}</p>
              <p className="text-muted-foreground">{mark.detail}</p>
            </div>
          )}
        </div>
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
