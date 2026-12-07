import type { ProjectTicket } from "@/lib/projectTicketsApi";
import {
  appendReplyQuote,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
} from "@/lib/replyDraft";
import { getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";

type QuotedTicket = Pick<ProjectTicket, "id" | "project_id" | "title">;

/** How a chat quotes a ticket: its title, then the IDs an agent looks it up by. */
export function ticketQuote(ticket: QuotedTicket): string {
  return `${ticket.title}\n${ticketReference(ticket)}`;
}

function ticketReference(ticket: QuotedTicket): string {
  return `Ticket ID: ${ticket.id}\nProject ID: ${ticket.project_id}`;
}

/** An explicit Ask action adds a removable quote without replacing the session's draft. */
export function addTicketToSessionDraft(sessionId: string, ticket: QuotedTicket) {
  const draft = getSessionDraft(sessionId) ?? { text: "", files: [] };
  const restored = restoreReplyDraft(draft.text, draft.replyDraft);
  const reference = ticketReference(ticket);
  if (restored.quotes.some((quote) => quote.text.endsWith(reference))) return;
  const next = appendReplyQuote(restored, ticketQuote(ticket));
  setSessionDraft(sessionId, {
    ...draft,
    text: serializeReplyDraft(next),
    replyDraft: snapshotReplyDraft(next),
  });
}
