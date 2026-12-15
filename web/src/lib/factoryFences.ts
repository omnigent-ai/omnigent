// Fenced blocks a Factory role writes in its chat replies, which the chat draws as cards.
// The server writes them too (`mandate_proposal_fence` in omnigent/factory/beta/mandates.py),
// and both sides' tests pin the format.

/** The info string of a block that shows one mandate proposal as its card. */
export const MANDATE_PROPOSAL_FENCE = "factory-mandate-proposal";

/** A block asking for a mandate proposal's card; the card loads the proposal by id. */
export interface MandateProposalFence {
  kind: "mandate-proposal";
  proposalId: string;
}

/** Every card a fenced block can ask for. */
export type FactoryFence = MandateProposalFence;

// Proposal ids are 32 lowercase hex digits, as the server mints them.
const PROPOSAL_ID = /^[0-9a-f]{32}$/;

/**
 * The card a fenced block asks for, or `null` for any other block, which stays code.
 *
 * @param language - The block's info string, lowercased.
 * @param body - The block's text, a JSON object with `"id": "<proposal id>"`. Unknown keys
 *   are ignored, so a newer server can add one without older clients dropping the card.
 */
export function parseFactoryFence(language: string, body: string): FactoryFence | null {
  if (language !== MANDATE_PROPOSAL_FENCE) return null;
  let value: unknown;
  try {
    value = JSON.parse(body);
  } catch {
    return null;
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const { id } = value as Record<string, unknown>;
  if (typeof id !== "string" || !PROPOSAL_ID.test(id)) return null;
  return { kind: "mandate-proposal", proposalId: id };
}
