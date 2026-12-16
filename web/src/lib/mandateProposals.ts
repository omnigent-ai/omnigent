// Whether a waiting mandate proposal was replaced by a newer one from its session: the one
// rule the chat card and the Mandate dialog share. The server refuses to accept one.

import type { MandateProposal } from "@/lib/factoryApi";

/**
 * What an older server adds to a listed proposal: it sends the stored document whole, with the
 * row's time, which a "replaced" mark moves. The document keeps the mark and when it was proposed.
 */
interface StoredProposalFields {
  proposed_ns?: unknown;
  proposed_at?: unknown;
  replaced_by?: unknown;
}

/** When *item* was proposed, in seconds, whatever marks it has had since. */
function proposedAt(item: MandateProposal & StoredProposalFields): number {
  if (typeof item.proposed_ns === "number") return item.proposed_ns / 1e9;
  return typeof item.proposed_at === "number" ? item.proposed_at : item.updated_at;
}

/**
 * Whether *proposal* was replaced, so it can be dismissed but not accepted: the server says so,
 * an older server's stored mark does, or a newer proposal from its session is among *waiting*.
 * The server can't always say (an older one doesn't, and a mark can fail to save), so the
 * comparison runs whenever it doesn't say yes.
 */
export function isReplacedProposal(
  proposal: MandateProposal,
  waiting: readonly MandateProposal[],
): boolean {
  if (proposal.replaced === true) return true;
  if (typeof (proposal as StoredProposalFields).replaced_by === "string") return true;
  const session = proposal.source_session_id;
  return (
    session !== null &&
    waiting.some(
      (item) =>
        item.id !== proposal.id &&
        item.source_session_id === session &&
        proposedAt(item) > proposedAt(proposal),
    )
  );
}
