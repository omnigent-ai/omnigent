import type { Conversation } from "@/hooks/useConversations";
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
  // Members without a saved place list first, in the list's order; the rest follow it.
  const compare = (a: Conversation, b: Conversation) => {
    const placeA = savedNestPlace(a);
    const placeB = savedNestPlace(b);
    if ((placeA === null) !== (placeB === null)) return placeA === null ? -1 : 1;
    return (placeA ?? 0) - (placeB ?? 0) || rank(a) - rank(b);
  };
  for (const members of families.values()) {
    const nested = members.splice(1);
    members.push(
      ...nested.filter(isLocalDraft),
      ...nested.filter((row) => !isLocalDraft(row)).sort(compare),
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

/** A nested member's saved place under its parent, or `null` when it has none. */
export function savedNestPlace(row: Conversation): number | null {
  const place = row.family?.position;
  return typeof place === "number" ? place : null;
}

/**
 * Each nested member's place after putting `order` in that order, as the server
 * saves it: listed members fill the places they hold, unplaced ones ahead of every
 * placed member, so unlisted members keep their order. An empty order clears all.
 */
export function mergeNestOrder(
  places: ReadonlyMap<string, number | null>,
  order: readonly string[],
): Map<string, number | null> {
  const merged = new Map<string, number | null>([...places.keys()].map((id) => [id, null]));
  if (order.length === 0) return merged;
  const listed = new Set(order);
  const placed = [...places]
    .filter((entry): entry is [string, number] => entry[1] !== null)
    .sort(([leftId, left], [rightId, right]) =>
      left !== right ? left - right : leftId < rightId ? -1 : leftId > rightId ? 1 : 0,
    )
    .map(([id]) => id);
  const leading = order.filter((id) => (places.get(id) ?? null) === null).length;
  let next = 0;
  const slots: (string | null)[] = [...Array<null>(leading).fill(null), ...placed];
  slots.forEach((slot, index) => {
    merged.set(slot === null || listed.has(slot) ? order[next++] : slot, index);
  });
  return merged;
}

export function isIndentedSibling(row: Conversation): boolean {
  return !!row.family?.representative_id && row.family.representative_id !== row.id;
}
