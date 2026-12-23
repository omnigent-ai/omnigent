// Reading a ticket's open ask: whom it waits on, from the viewer's side, and the
// comment that one of the agent's offered choices posts.

import type { TicketAsk } from "@/lib/factoryApi";
import { personName } from "./factoryTicketLabels";

/** Whom an open ask waits on: the viewer, other people, or nobody the server named. */
export type AskAudience = { kind: "you" } | { kind: "others"; names: string[] } | { kind: "none" };

export function askAudience(ask: TicketAsk, viewerId: string | null): AskAudience {
  // The server never routes an ask to the person who raised it.
  const responders = (
    (ask.reason === "approved" ? ask.deciders : undefined) ??
    ask.responders ??
    []
  ).filter((id) => id !== ask.raised_by_user_id);
  if (viewerId !== null && responders.includes(viewerId)) return { kind: "you" };
  if (responders.length === 0) return { kind: "none" };
  return { kind: "others", names: responders.map(personName) };
}

/** Whether the card's open question waits on the viewer, which its hand mark says. */
export function askNeedsViewer(
  ask: TicketAsk | null | undefined,
  viewerId: string | null,
): boolean {
  return ask ? askAudience(ask, viewerId).kind === "you" : false;
}

/** A ticket ask's kind and actual audience; this offers no sign-off or permission action. */
export function askAttentionText(ask: TicketAsk, viewerId: string | null): string {
  const audience = askAudience(ask, viewerId);
  if (
    ask.reason === "approved" &&
    ask.deciders !== undefined &&
    viewerId !== null &&
    viewerId !== ask.raised_by_user_id &&
    ask.responders?.includes(viewerId) &&
    audience.kind !== "you"
  )
    return `You're named for context · ${waitingOnText(audience)}`;
  if (audience.kind === "you")
    return ask.reason === "question" ? "Question for you" : "Your sign-off is needed";
  if (audience.kind === "none")
    return ask.reason === "question" ? "Response needed" : "Sign-off needed";
  const kind = ask.reason === "question" ? "Question" : "Sign-off";
  return `${kind} · ${waitingOnText(audience)}`;
}

/** "Waiting on Ann Lee", "Waiting on Ann Lee and 2 others", or the generic line. */
export function waitingOnText(audience: AskAudience): string {
  if (audience.kind === "you") return "Waiting on you";
  if (audience.kind === "none") return "Response needed";
  const [first, ...rest] = audience.names;
  if (rest.length === 0) return `Waiting on ${first}`;
  return `Waiting on ${first} and ${rest.length} ${rest.length === 1 ? "other" : "others"}`;
}

/** The comment a one-click answer posts; the server routes it. */
export function decisionComment(option: string): string {
  return `Decision: ${option}`;
}
