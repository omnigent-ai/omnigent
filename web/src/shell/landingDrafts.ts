import type { LandingDraftState } from "./NewChatDialog";

/**
 * New session's parked drafts, one slot per source session (`null` for New session without
 * one). They survive navigation within this page load; a refresh brings back only their text
 * and tags, from sessionStorage.
 */
export const landingDrafts = new Map<string | null, LandingDraftState>();

/**
 * Whether New session's draft (the one without a source session) holds text a link from the
 * `spaceId` space put there, edited or not. A later request from that space can add to it
 * instead of replacing what the viewer wrote.
 */
export function newSessionHoldsSpaceDraft(spaceId: string): boolean {
  const draft = landingDrafts.get(null)?.draft;
  return draft?.spaceId === spaceId && draft.message.trim() !== "";
}
