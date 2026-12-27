import type { Conversation } from "@/hooks/useConversations";
import { CREATED_BY_SESSION_LABEL_KEY, isFactoryRoleSession } from "./sessionCapabilities";
import { PINNED_LABEL_KEY } from "./sessionListCache";

/** Families that list only their head row, keyed by family id. */
export type CollapsedSessionFamilies = Pick<ReadonlySet<string>, "has">;

/**
 * Persisted family members switch from the session title; local drafts keep their
 * sidebar navigation and discard action. The head stands in for an open nested agent.
 */
export const EVERY_SESSION_FAMILY_COLLAPSED: CollapsedSessionFamilies = { has: () => true };

/** Legacy personal pins do not detach members from their family. */
export function isSessionPinned(row: Conversation, pinnedIds?: ReadonlySet<string>): boolean {
  if (row.family?.pinned) return true;
  if (isIndentedSibling(row)) return pinnedIds?.has(row.family!.representative_id!) === true;
  return row.labels?.[PINNED_LABEL_KEY] !== undefined || pinnedIds?.has(row.id) === true;
}

/** Whether consecutive rows belong to the same session family. */
export function continuesSessionFamily(row: Conversation, previous: Conversation): boolean {
  return row.family != null && row.family.id === previous.family?.id;
}

/** Display groups retain a surviving representative while deletion metadata refreshes. */
export function sessionFamilyGroups(rows: readonly Conversation[]): Map<string, Conversation[]> {
  const families = new Map<string, Conversation[]>();
  for (const row of rows) {
    if (!row.family) continue;
    const members = families.get(row.family.id) ?? [];
    members.push(row);
    families.set(row.family.id, members);
  }
  // ponytail: visual promotion uses loaded peers; server metadata still owns membership.
  for (const [familyId, members] of families) {
    const representativeId = members.find((row) => row.family?.representative_id === row.id)?.id;
    members.sort(
      (a, b) =>
        Number(b.id === representativeId) - Number(a.id === representativeId) ||
        a.created_at - b.created_at ||
        Number(b.id === familyId) - Number(a.id === familyId) ||
        a.id.localeCompare(b.id),
    );
    // The head row stays first; nested sessions list newest first beneath it.
    members.push(...members.splice(1).reverse());
  }
  return families;
}

/** Whether an agent created the session; role sessions count as made by people. */
function isAgentCreatedSession(row: Conversation): boolean {
  return row.labels?.[CREATED_BY_SESSION_LABEL_KEY] != null && !isFactoryRoleSession(row);
}

/**
 * A project lists role sessions and the sessions people made there: one an agent
 * created shows only nested under such a session, never on its own or as a head.
 */
export function withoutAgentCreatedHeads(rows: readonly Conversation[]): Conversation[] {
  const families = sessionFamilyGroups(rows);
  return rows.filter((row) => {
    const head = row.family ? families.get(row.family.id)![0] : row;
    return !isAgentCreatedSession(head);
  });
}

function isLocalDraft(row: Conversation): boolean {
  return row.provisional === true || row.nested_draft_source_id !== undefined;
}

/** Keep each family's slot in `rows`: head, then local drafts, then members in `memberOrder`. */
export function orderSessionFamilies(
  rows: readonly Conversation[],
  collapsedFamilies?: CollapsedSessionFamilies,
  memberOrder: readonly Conversation[] = rows,
): Conversation[] {
  const families = sessionFamilyGroups(rows);
  const position = new Map(memberOrder.map((row, index) => [row.id, index]));
  const rank = (row: Conversation) => position.get(row.id) ?? position.size;
  for (const members of families.values()) {
    const nested = members.splice(1);
    members.push(
      ...nested.filter(isLocalDraft),
      ...nested.filter((row) => !isLocalDraft(row)).sort((a, b) => rank(a) - rank(b)),
    );
  }
  const emitted = new Set<string>();
  const result: Conversation[] = [];
  for (const row of rows) {
    if (emitted.has(row.id)) continue;
    const members = row.family ? families.get(row.family.id)! : [row];
    const collapsed = row.family && collapsedFamilies?.has(row.family.id);
    for (const member of members) {
      const retainDraft =
        collapsedFamilies === EVERY_SESSION_FAMILY_COLLAPSED && isLocalDraft(member);
      if (!emitted.has(member.id) && (!collapsed || member === members[0] || retainDraft))
        result.push(member);
      emitted.add(member.id);
    }
  }
  return result;
}

/**
 * The rows a collapsed project folder keeps listing for the open session: its family,
 * so nested sessions stay reachable. A collapsed family shows only its head, so an
 * open nested member of one is held alone, or by its head when every family collapses.
 */
export function heldFolderRows(
  rows: readonly Conversation[],
  openId: string | null | undefined,
  collapsedFamilies: CollapsedSessionFamilies,
): Conversation[] {
  const open = rows.find((row) => row.id === openId);
  if (!open) return [];
  const familyId = open.family?.id;
  if (familyId === undefined) return [open];
  const members = orderSessionFamilies(rows.filter((row) => row.family?.id === familyId));
  if (!collapsedFamilies.has(familyId) || members[0] === open) return members;
  return collapsedFamilies === EVERY_SESSION_FAMILY_COLLAPSED
    ? orderSessionFamilies(members, collapsedFamilies)
    : [open];
}

export function isIndentedSibling(row: Conversation): boolean {
  return !!row.family?.representative_id && row.family.representative_id !== row.id;
}
