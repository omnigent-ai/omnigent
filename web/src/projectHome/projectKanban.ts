import type { Conversation } from "@/hooks/useConversations";
import type {
  ProjectKanbanPlacement,
  ProjectKanbanPlacements,
} from "@/lib/projectKanbanPreferences";
import { canFlagUnread } from "@/lib/sessionMute";
import { sessionFamilyGroups } from "@/lib/sessionFamilies";
import {
  conversationDisplayLabel,
  dedupeConversationsById,
  filterConversations,
  isSharedAutomationRun,
  sessionInSidebarFolder,
  STATUS_BUCKETS,
  type StatusBucket,
} from "@/shell/sidebarNav";

export interface KanbanCard {
  /** The family's head row, or the lone session. */
  conversation: Conversation;
  /** Every session the card stands for, head first. */
  members: Conversation[];
  column: StatusBucket;
  /** Nested members that put the card in Needs attention when its head doesn't need it. */
  attentionMembers: Conversation[];
  /** The family head's title on a nested session's own card; absent otherwise. */
  familyHeadLabel?: string;
}

/**
 * A nested member that failed before the family's latest activity: it keeps
 * its own Failed state but no longer holds the whole family in Needs attention.
 */
function isStaleNestedFailure(member: Conversation, members: readonly Conversation[]): boolean {
  if (member.status !== "failed" || (member.pending_elicitations_count ?? 0) > 0) return false;
  // Status changes do not advance updated_at. Some failures have no recorded
  // timestamp, so keep those visible rather than guessing their age.
  const failedAt = Number(member.labels?.["omnigent.last_task_error_at"]);
  if (!Number.isFinite(failedAt) || failedAt <= 0) return false;
  const latestActivity = Math.max(failedAt, member.updated_at);
  return members.some((other) => other !== member && other.updated_at > latestActivity);
}

/**
 * The title of the family a nested row belongs to: its representative's, even
 * when that row isn't loaded. Null for a family head or a lone session.
 */
function nestedFamilyHeadLabel(
  row: Conversation,
  families: ReadonlyMap<string, Conversation[]>,
): string | null {
  const family = row.family!;
  const head = families.get(family.id)![0];
  if (family.representative_id === null)
    return head === row ? null : conversationDisplayLabel(head);
  if (row.id === family.representative_id) return null;
  return head.id === family.representative_id
    ? conversationDisplayLabel(head)
    : family.representative_title || null;
}

/**
 * A family's lane: its most urgent member's, except that a nested failure older
 * than the family's latest activity doesn't count. `counted` lists the nested
 * members that do count, with their lanes.
 */
function familyLane(
  members: readonly Conversation[],
  columnOf: (row: Conversation) => StatusBucket,
): {
  column: StatusBucket;
  headColumn: StatusBucket;
  counted: { member: Conversation; bucket: StatusBucket }[];
} {
  const [head, ...nested] = members;
  const headColumn = columnOf(head);
  const counted = nested.flatMap((member) => {
    const bucket = columnOf(member);
    return bucket === "Needs attention" && isStaleNestedFailure(member, members)
      ? []
      : [{ member, bucket }];
  });
  const column =
    STATUS_BUCKETS[
      Math.min(
        STATUS_BUCKETS.indexOf(headColumn),
        ...counted.map(({ bucket }) => STATUS_BUCKETS.indexOf(bucket)),
      )
    ];
  return { column, headColumn, counted };
}

/** The board's left-to-right lanes, so a finished turn moves right into Unread beside Done. */
export const KANBAN_COLUMNS: readonly StatusBucket[] = [
  "Draft",
  "Needs attention",
  "Working",
  "Unread",
  "Done",
];

/**
 * The board's unarchived sessions, filed as the sidebar folder files them: the
 * viewer's own project sessions and, on the default automation board, other
 * users' runs shared with the viewer from the sidebar's loaded rows.
 */
export function projectBoardRows(
  projectRows: readonly Conversation[],
  loadedRows: readonly Conversation[],
  project: { id: string | null; name: string },
  viewerId: string | null,
): Conversation[] {
  const sharedRuns = loadedRows.filter((row) => isSharedAutomationRun(row, viewerId));
  return dedupeConversationsById([...projectRows, ...sharedRuns]).filter(
    (row) => !row.archived && sessionInSidebarFolder(row, project, viewerId, true),
  );
}

/**
 * One card per family (or lone session) in the sidebar's Status-grouping columns,
 * keeping the rows' order. A family sits in its most urgent member's column,
 * except that a nested failure older than the family's latest activity doesn't count.
 * With `nestedCards`, every session gets its own card in its own column instead.
 */
export function kanbanColumns(
  rows: readonly Conversation[],
  columnOf: (row: Conversation) => StatusBucket,
  { nestedCards = false }: { nestedCards?: boolean } = {},
): Map<StatusBucket, KanbanCard[]> {
  const columns = new Map<StatusBucket, KanbanCard[]>(KANBAN_COLUMNS.map((column) => [column, []]));
  const families = sessionFamilyGroups(rows);
  if (nestedCards) {
    for (const row of rows) {
      const familyHeadLabel = row.family ? nestedFamilyHeadLabel(row, families) : null;
      const column = columnOf(row);
      columns.get(column)!.push({
        conversation: row,
        members: [row],
        column,
        attentionMembers: [],
        ...(familyHeadLabel !== null ? { familyHeadLabel } : {}),
      });
    }
    return columns;
  }
  const placed = new Set<string>();
  for (const row of rows) {
    if (placed.has(row.id)) continue;
    const members = row.family ? families.get(row.family.id)! : [row];
    for (const member of members) placed.add(member.id);
    const head = members[0];
    const { column, headColumn, counted } = familyLane(members, columnOf);
    const attentionMembers =
      headColumn === "Needs attention"
        ? []
        : counted.filter(({ bucket }) => bucket === "Needs attention").map(({ member }) => member);
    columns.get(column)!.push({ conversation: head, members, column, attentionMembers });
  }
  return columns;
}

/** The card's note, beside "N nested", on nested sessions that put it in Needs attention. */
export function nestedAttentionLabel(card: KanbanCard): string | null {
  const count = card.attentionMembers.length;
  if (count === 0) return null;
  const onlyFailures = card.attentionMembers.every(
    (member) => member.status === "failed" && (member.pending_elicitations_count ?? 0) === 0,
  );
  return onlyFailures ? `${count} failed` : `${count} need${count === 1 ? "s" : ""} attention`;
}

/** Cards with any session matching the search, by the sidebar search's title-or-id rule. */
export function filterKanbanCards(cards: readonly KanbanCard[], searchQuery: string): KanbanCard[] {
  return cards.filter((card) => filterConversations(card.members, searchQuery).length > 0);
}

/** How recently a session must have been created to count as a new arrival. */
export const KANBAN_ARRIVAL_WINDOW_S = 60;

/**
 * Ids of rows that just joined the board, adding them to `known`. Older rows
 * revealed by paging, or seen before, don't count.
 *
 * :param rows: The board's current rows.
 * :param known: Ids already on the board; updated in place.
 * :param nowS: The current time, in epoch seconds.
 * :returns: The newly arrived ids, in row order.
 */
export function takeArrivals(
  rows: readonly Conversation[],
  known: Set<string>,
  nowS: number,
): string[] {
  const arrivals: string[] = [];
  for (const row of rows) {
    if (known.has(row.id)) continue;
    known.add(row.id);
    if (nowS - row.created_at <= KANBAN_ARRIVAL_WINDOW_S) arrivals.push(row.id);
  }
  return arrivals;
}

/** How a drop changes the card's read state: Done marks it read, Unread marks it unread. */
export type KanbanReadChange = "mark_read" | "mark_unread";

export interface KanbanDrop {
  readChange: KanbanReadChange | null;
}

/**
 * What dropping a card on a lane does; null snaps it back. Any lane but the
 * card's own accepts it, except Unread for a session that can't be flagged unread.
 */
export function kanbanDrop(card: KanbanCard, target: StatusBucket): KanbanDrop | null {
  if (card.column === target) return null;
  if (target === "Unread" && !canFlagUnread(card.conversation)) return null;
  if (target === "Done") return { readChange: "mark_read" };
  if (target === "Unread") return { readChange: "mark_unread" };
  return { readChange: null };
}

/**
 * The state a placement holds for: the inputs to the session's live lane, and
 * its last activity unless it is running, when its end changes the status instead.
 */
export function kanbanPlacementKey(row: Conversation): string {
  const running = row.status === "running" || Boolean(row.background_work_running);
  const pending = row.pending_elicitations_count ?? 0;
  return JSON.stringify([
    row.status ?? null,
    pending,
    // The revision catches a same-count approval swap. It is per server process,
    // so a reset can only send a card with pending approvals back to Needs attention.
    pending > 0 ? (row.pending_elicitations_revision ?? null) : null,
    row.blocked_on ?? null,
    Boolean(row.background_work_running),
    row.labels?.["omnigent.last_task_error_at"] ?? null,
    running ? null : row.updated_at,
  ]);
}

/** Whether the viewer has the session unread: unseen output, or flagged unread by hand. */
export type IsUnread = (sessionId: string) => boolean;

/**
 * Whether the placement still applies: the session's state is unchanged and its
 * card head is still unread, or still read. A session that can't be flagged
 * unread never holds its own Unread placement.
 */
function placementHolds(
  row: Conversation,
  placement: ProjectKanbanPlacement,
  isUnread: IsUnread,
): boolean {
  if (placement.key !== kanbanPlacementKey(row)) return false;
  if (isUnread(placement.readStateOf) !== placement.unread) return false;
  return !(placement.lane === "Unread" && placement.readStateOf === row.id && !canFlagUnread(row));
}

/** The lane the viewer moved the session to while its state is unchanged, or its live lane. */
export function placedKanbanColumn(
  row: Conversation,
  liveColumn: StatusBucket,
  placements: ProjectKanbanPlacements,
  isUnread: IsUnread,
): StatusBucket {
  const placement = placements[row.id];
  if (placement === undefined || !placementHolds(row, placement, isUnread)) {
    return liveColumn;
  }
  return placement.lane;
}

/**
 * Ids of placed sessions among `rows` whose state has changed since. Dropping
 * them keeps a later return to the same state, such as failing again, from reviving them.
 */
export function releasedKanbanPlacements(
  rows: readonly Conversation[],
  placements: ProjectKanbanPlacements,
  isUnread: IsUnread,
): string[] {
  return rows.flatMap((row) => {
    const placement = placements[row.id];
    return placement !== undefined && !placementHolds(row, placement, isUnread) ? [row.id] : [];
  });
}

/**
 * The placements after moving the card to `target`, once the drop's read change
 * has applied. A card moved back to its live lane drops every member's placement,
 * so it follows that lane again; otherwise each member whose own live lane isn't
 * `target` is held there. Every member follows the head's read state, so reading
 * the head releases the card.
 */
export function placeKanbanCard(
  placements: ProjectKanbanPlacements,
  card: KanbanCard,
  target: StatusBucket,
  liveColumnOf: (row: Conversation) => StatusBucket,
  isUnread: IsUnread,
  placedAt: number,
): ProjectKanbanPlacements {
  const next: Record<string, ProjectKanbanPlacement> = withoutKanbanPlacements(
    placements,
    card.members.map((member) => member.id),
  );
  if (familyLane(card.members, liveColumnOf).column === target) return next;
  const readStateOf = card.conversation.id;
  const unread = isUnread(readStateOf);
  for (const member of card.members) {
    if (liveColumnOf(member) === target) continue;
    next[member.id] = {
      lane: target,
      key: kanbanPlacementKey(member),
      readStateOf,
      unread,
      placedAt,
    };
  }
  return next;
}

/** The placements without those of the sessions in `ids`. */
export function withoutKanbanPlacements(
  placements: ProjectKanbanPlacements,
  ids: readonly string[],
): Record<string, ProjectKanbanPlacement> {
  const removed = new Set(ids);
  return Object.fromEntries(Object.entries(placements).filter(([id]) => !removed.has(id)));
}
