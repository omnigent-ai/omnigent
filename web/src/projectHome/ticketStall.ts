import { absoluteTime } from "@/lib/relativeTime";
import type { ProjectTicket } from "@/lib/projectTicketsApi";

/** "Waiting until Nov 27, 10:00 AM" from a `waiting` label's "<ISO time> <note>". */
export function untilLabel(value: string): { label: string; detail: string } {
  const [when = "", ...note] = value.trim().split(/\s+/);
  const at = Date.parse(when);
  const label = Number.isFinite(at) ? `Waiting until ${absoluteTime(at)}` : "Waiting";
  return { label, detail: note.join(" ") || "A planned wait; the work picks up then." };
}

/** `?stalled=1` narrows the board's lanes to their stalled cards. */
export const STALLED_PARAM = "stalled";
export const STALLED_VALUE = "1";

/** Whether the card's wait has run past its kind's limit at *nowMs*. */
export function waitTooLong(ticket: Pick<ProjectTicket, "wait">, nowMs: number): boolean {
  const wait = ticket.wait;
  if (!wait?.after_s || wait.since === undefined) return false;
  return nowMs / 1000 - wait.since >= wait.after_s;
}

/**
 * Whether the card counts as stuck at *nowMs*: idle past its stage's threshold, or
 * waiting past its wait's limit. The stalled chip and filter count both.
 */
export function ticketStalled(
  ticket: Pick<ProjectTicket, "stall" | "wait">,
  nowMs: number,
): boolean {
  const stall = ticket.stall;
  if (stall) return nowMs / 1000 - stall.idle_since >= stall.after_s;
  return waitTooLong(ticket, nowMs);
}

/** The router as the button names it: "the Lead", or another persona by name. */
export function routerLabel(name: string): string {
  return name === "Lead" ? "the Lead" : name;
}

/**
 * The comment Wake the Lead posts: it @mentions the router, which delivers it to them.
 * *waitingOn* names what a long wait waits on, e.g. "Waiting to land"; else it's a stall.
 */
export function wakeRouterComment(routerName: string, idleFor: string, waitingOn?: string): string {
  const why = waitingOn
    ? `has been ${waitingOn.charAt(0).toLowerCase()}${waitingOn.slice(1)} for ${idleFor}`
    : `has had no one on it for ${idleFor}`;
  return `@${routerName} this ticket ${why}. Please find out why and get it moving.`;
}
