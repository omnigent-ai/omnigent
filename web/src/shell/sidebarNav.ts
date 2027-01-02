import { arrayMove } from "@dnd-kit/sortable";
import type { Conversation, SessionSortBy } from "@/hooks/useConversations";
import { nativeCodingAgentForWrapper, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";
import { getOptimisticTitle } from "@/lib/optimisticTitles";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import {
  DEFAULT_AUTOMATION_PROJECT,
  SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
  SCHEDULED_TASK_LAUNCH_LABEL_KEY,
  SCHEDULED_TASK_ORIGIN_LABEL_KEY,
} from "@/lib/automationSessions";
import type { SidebarCustomOrder } from "@/lib/sidebarViewPreferences";
import { isIndentedSibling, isSessionPinned, orderSessionFamilies } from "@/lib/sessionFamilies";

export const PINNED_CONVERSATION_IDS_STORAGE_KEY = "omnigent:pinned-conversation-ids";

// ── Legacy localStorage pin helpers ───────────────────────────────────────
//
// Pins are server-authoritative now, but two paths still touch the legacy
// localStorage key: the one-time server migration, and the pin toggle's
// fallback when the server can't yet store pins (`filterHonored === false` — a
// pre-upgrade server that ignores `?pinned=true`). Kept in this leaf module so
// both the Sidebar and the `useConversations` toggle hook can use them without
// an import cycle.

/** Read the legacy pin ids, migrated to bare-hex form. Corrupt/absent ⇒ []. */
export function readPinnedConversationIds(): string[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(PINNED_CONVERSATION_IDS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    // Migrate legacy prefixed ids (``conv_<hex>``) to the bare-hex form the API
    // returns post id-to-binary migration; callers re-persist so the one-time
    // rewrite is durable across reloads.
    return migratePinnedConversationIds(
      parsed.filter((value): value is string => typeof value === "string"),
    );
  } catch {
    // Browser storage is user-editable and can contain stale/corrupt values.
    // Treat bad pin state as "no pins" instead of breaking navigation.
    return [];
  }
}

/** Remove the legacy pin key entirely (migration complete). */
export function clearLegacyPinnedConversationIds(): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(PINNED_CONVERSATION_IDS_STORAGE_KEY);
  } catch {
    // Best-effort cleanup — a stale key is harmless (dedup + migration guard
    // skip already-known ids), so a failure here needn't surface.
  }
}

// Overwrite the legacy key with exactly `ids` (empty ⇒ remove). Throws if the
// browser rejects the write (e.g. storage quota exceeded); no window ⇒ no-op.
function writeLegacyPinnedConversationIdsOrThrow(ids: readonly string[]): void {
  if (typeof window === "undefined") return;
  if (ids.length === 0) {
    window.localStorage.removeItem(PINNED_CONVERSATION_IDS_STORAGE_KEY);
  } else {
    window.localStorage.setItem(PINNED_CONVERSATION_IDS_STORAGE_KEY, JSON.stringify(ids));
  }
}

// Overwrite the legacy key with exactly `ids` (empty ⇒ remove). Best-effort:
// swallows write errors. Used by the migration to retain only the pins whose
// server write failed — a failure here just means the migration retries on the
// next load, so it must not surface.
export function writeLegacyPinnedConversationIds(ids: readonly string[]): void {
  try {
    writeLegacyPinnedConversationIdsOrThrow(ids);
  } catch {
    // Best-effort — a failed write is retried on the next load.
  }
}

/**
 * Add or remove a single id in the legacy localStorage pin list, most-recently-
 * pinned-first (matching the pre-server ordering the migration relies on).
 * Used by the pin toggle's old-server fallback so a pin created before the
 * server upgrade survives in localStorage and later migrates like any other
 * pre-upgrade pin.
 *
 * Throws if the write fails (unlike the migration's best-effort write): this is
 * the fallback's ONLY persistence, so a swallowed failure would let the toggle
 * report success while the pin silently vanishes on reload. Throwing rejects
 * the mutation instead, so its optimistic patch rolls back and the UI honestly
 * shows the pin didn't take — matching the server PATCH path's failure handling.
 */
export function setLegacyPinnedConversationId(id: string, pinned: boolean): void {
  const rest = readPinnedConversationIds().filter((x) => x !== id);
  writeLegacyPinnedConversationIdsOrThrow(pinned ? [id, ...rest] : rest);
}

// Titles of sidebar sections the user has collapsed, e.g. ["Archived"].
// Keyed by display title — stable identifiers for these fixed groups.
export const COLLAPSED_SIDEBAR_SECTIONS_STORAGE_KEY = "omnigent:collapsed-sidebar-sections";

// Names of project folders the user has expanded. Project folders default to
// COLLAPSED (so the sidebar stays short as project count grows), so this is
// the inverse of the fixed-section collapse set: a project shows its rows only
// when its name is present here.
export const EXPANDED_PROJECT_SECTIONS_STORAGE_KEY = "omnigent:expanded-project-sections";

// Ids of session families (a session and its nested agents) the user has
// collapsed. Families default to expanded, so only collapsed ids are stored.
export const COLLAPSED_SESSION_FAMILIES_STORAGE_KEY = "omnigent:collapsed-session-families";
// A family deleted while collapsed never leaves the list, so keep only the newest ids.
export const MAX_STORED_COLLAPSED_SESSION_FAMILIES = 500;

// Ids of automation families the user has expanded. Automation families default to
// collapsed, so their runs don't fill the sidebar; this is the inverse of the collapsed set.
export const EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY = "omnigent:expanded-automation-families";

// Snapshot of the active chat's updated_at at the moment the user
// entered it. Used as the sort key for the active row so subsequent
// updated_at bumps (the user sending a message) don't move it.
export interface ActiveChatOverride {
  id: string;
  updatedAt: number;
}

// Exported so other surfaces (e.g. the Agents rail's main row) show the
// same friendly product names for native-wrapper sessions.
export const CLAUDE_NATIVE_DEFAULT_LABEL = "Claude Code";
export const CODEX_NATIVE_DEFAULT_LABEL = "Codex";
export const PI_NATIVE_DEFAULT_LABEL = "Pi";

export type ConversationIconKind =
  | "claude"
  | "codex"
  | "opencode"
  | "pi"
  | "cursor"
  | "kiro"
  | "goose"
  | "antigravity"
  | "qwen"
  | "kimi"
  | "hermes"
  | "devin"
  | "nessie"
  | null;

// Display label for a session with no title and no native-wrapper name —
// shown in the sidebar row and as the browser tab title fallback.
export const UNTITLED_CONVERSATION_LABEL = "New session";

function wrapperLabel(conversation: Conversation): string | undefined {
  return conversation.labels?.[WRAPPER_LABEL_KEY];
}

function nativeWrapperLabel(conversation: Conversation): string | null {
  const wrapper = wrapperLabel(conversation);
  return nativeCodingAgentForWrapper(wrapper)?.displayName ?? null;
}

export function getConversationIconKind(conversation: Conversation): ConversationIconKind {
  const wrapper = wrapperLabel(conversation);
  const nativeAgent = nativeCodingAgentForWrapper(wrapper);
  if (nativeAgent != null) return nativeAgent.iconKind;
  if (conversation.agent_name === "nessie") return "nessie";
  return null;
}

export function getConversationAgentType(conversation: Conversation): string {
  const label = nativeWrapperLabel(conversation);
  if (label !== null) return label;
  if (conversation.agent_name) {
    return conversation.agent_name;
  }
  return "Other";
}

/**
 * Whether the viewer owns a session. Prefer an explicit owner; otherwise use the
 * permission level, with null preserving single-user ownership.
 */
export function isOwnedByViewer(
  conversation: Pick<Conversation, "owner"> & Partial<Pick<Conversation, "permission_level">>,
  viewerId: string | null,
): boolean {
  const owner = conversation.owner ?? null;
  if (owner !== null) return owner === viewerId;
  return isOwnerLevel(conversation.permission_level ?? null);
}

/** Project folders and Canvas tabs contain only viewer-owned members. */
export function sessionBelongsToProject(
  conversation: Pick<Conversation, "owner" | "project_id"> & {
    labels?: Record<string, string> | null;
  },
  project: { id: string | null; name: string },
  viewerId: string | null,
): boolean {
  return (
    isOwnedByViewer(conversation, viewerId) &&
    project.id !== null &&
    conversation.project_id === project.id
  );
}

/**
 * Whether *conversation* is another user's automation run shared with the
 * viewer: the session a run created (a fork drops its initial-run label), or one
 * launched from a run's session tree.
 */
export function isSharedAutomationRun(
  conversation: Conversation,
  viewerId: string | null,
): boolean {
  if (isOwnedByViewer(conversation, viewerId)) return false;
  const labels = conversation.labels ?? {};
  return Boolean(
    (labels[SCHEDULED_TASK_ORIGIN_LABEL_KEY] && labels[SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY]) ||
    labels[SCHEDULED_TASK_LAUNCH_LABEL_KEY],
  );
}

/**
 * Sidebar folder membership: {@link sessionBelongsToProject}, and with
 * `includeSharedRuns` other users' automation runs shared with the viewer go
 * in the default automation folder, wherever their owner filed them.
 */
export function sessionInSidebarFolder(
  conversation: Conversation,
  project: { id: string | null; name: string },
  viewerId: string | null,
  includeSharedRuns: boolean,
): boolean {
  return (
    (project.id !== null &&
      sessionBelongsToProject(conversation, { ...project, id: project.id }, viewerId)) ||
    (includeSharedRuns &&
      project.name === DEFAULT_AUTOMATION_PROJECT &&
      isSharedAutomationRun(conversation, viewerId))
  );
}

/** A folder the sidebar shows for shared automation runs before the viewer has that project. */
export interface PlaceholderProjectFolder {
  id: null;
  name: string;
  placeholder: true;
}

/**
 * The viewer's project folders, plus a placeholder default automation folder
 * when `needed` and they have no project of that name. It takes the place a new
 * project would: by name, as the server sorts, or last under a manual order.
 * Creating the real project later replaces it in that spot.
 */
export function withAutomationFolder<Project extends { name: string }>(
  projects: Project[],
  needed: boolean,
  manualOrder: boolean,
): (Project | PlaceholderProjectFolder)[] {
  if (!needed || projects.some((project) => project.name === DEFAULT_AUTOMATION_PROJECT)) {
    return projects;
  }
  const folder: PlaceholderProjectFolder = {
    id: null,
    name: DEFAULT_AUTOMATION_PROJECT,
    placeholder: true,
  };
  const index = manualOrder
    ? -1
    : projects.findIndex((project) => project.name > DEFAULT_AUTOMATION_PROJECT);
  return index < 0
    ? [...projects, folder]
    : [...projects.slice(0, index), folder, ...projects.slice(index)];
}

export function conversationDisplayLabel(conversation: Conversation): string {
  if (conversation.title) return conversation.title;
  // Just-created session: its first prompt stands in until a real title lands.
  const optimistic = getOptimisticTitle(conversation.id);
  if (optimistic !== undefined) return optimistic;
  const label = nativeWrapperLabel(conversation);
  if (label !== null) return label;
  return UNTITLED_CONVERSATION_LABEL;
}

export function filterConversations(
  conversations: Conversation[],
  searchQuery: string,
): Conversation[] {
  const query = searchQuery.trim().toLocaleLowerCase();
  if (!query) return conversations;

  return conversations.filter((conversation) => {
    const display = conversationDisplayLabel(conversation).toLocaleLowerCase();
    const id = conversation.id.toLocaleLowerCase();
    return display.includes(query) || id.includes(query);
  });
}

/** A saved Custom order indexed for sorting. */
export interface CustomSortOrder {
  since: number;
  positions: ReadonlyMap<string, number>;
  memberPositions?: ReadonlyMap<string, ReadonlyMap<string, number>>;
}

export function customSortOrder(order: SidebarCustomOrder): CustomSortOrder {
  const positions = (ids: readonly string[]) => new Map(ids.map((id, index) => [id, index]));
  return {
    since: order.since,
    positions: positions(order.ids),
    memberPositions:
      order.members &&
      new Map(Object.entries(order.members).map(([family, ids]) => [family, positions(ids)])),
  };
}

function customOrderId(row: Conversation): string {
  return row.family?.id ?? row.id;
}

function isSavedSession(row: Conversation): boolean {
  return !row.provisional && row.nested_draft_source_id === undefined;
}

function applyMemberOrder(
  sorted: Conversation[],
  positions: ReadonlyMap<string, ReadonlyMap<string, number>>,
): void {
  const slots = new Map<string, number[]>();
  sorted.forEach((row, index) => {
    if (
      !row.family ||
      !positions.has(row.family.id) ||
      !isIndentedSibling(row) ||
      !isSavedSession(row)
    )
      return;
    const indices = slots.get(row.family.id) ?? [];
    indices.push(index);
    slots.set(row.family.id, indices);
  });
  for (const [family, indices] of slots) {
    const ranks = positions.get(family)!;
    const members = indices.map((index) => sorted[index]);
    members.sort(
      (left, right) => (ranks.get(left.id) ?? ranks.size) - (ranks.get(right.id) ?? ranks.size),
    );
    indices.forEach((index, offset) => {
      sorted[index] = members[offset];
    });
  }
}

// Newest first; equal timestamps fall back to id, so arrival order never shows.
// Freeze update timestamps for the active chat and hovered list; creation
// timestamps stay immutable, including when the selected order changes.
export function sortConversations(
  conversations: Conversation[],
  activeOverride: ActiveChatOverride | null,
  frozenKeys?: Map<string, number> | null,
  sortBy: SessionSortBy = "updated_at",
  custom?: CustomSortOrder | null,
): Conversation[] {
  const byId = new Map(conversations.map((row) => [row.id, row]));
  const sortRow = (row: Conversation) =>
    (row.provisional && byId.get(row.family?.representative_id ?? row.id)) || row;
  const effective = (row: Conversation): number => {
    const c = sortRow(row);
    const live = activeOverride?.id === c.id ? activeOverride.updatedAt : c.updated_at;
    const updatedAt = frozenKeys?.get(c.id) ?? live;
    frozenKeys?.set(c.id, updatedAt);
    return sortBy === "created_at" ? c.created_at : updatedAt;
  };
  // Custom: saved rows by position, later-created sessions above, history (ties too) below.
  const rank = (c: Conversation): number => {
    if (!custom) return 0;
    const representative = byId?.get(c.family?.representative_id ?? c.id) ?? c;
    return (
      custom.positions.get(customOrderId(c)) ??
      (representative.created_at > custom.since ? -1 : Infinity)
    );
  };
  const sorted = [...conversations].sort((a, b) => {
    const aSort = sortRow(a);
    const bSort = sortRow(b);
    const aRank = rank(aSort);
    const bRank = rank(bSort);
    if (aRank !== bRank) return aRank - bRank;
    const byTime =
      aRank === -1 ? bSort.created_at - aSort.created_at : effective(bSort) - effective(aSort);
    return byTime || bSort.id.localeCompare(aSort.id);
  });
  if (custom?.memberPositions) applyMemberOrder(sorted, custom.memberPositions);
  return sorted;
}

export function sidebarSortBy(base: SidebarCustomOrder["base"]): SessionSortBy {
  return base === "created" ? "created_at" : "updated_at";
}

/** Start Custom from the automatic order on screen: every loaded row keeps its slot. */
export function startCustomOrder(
  base: SidebarCustomOrder["base"],
  rows: Conversation[],
  activeOverride: ActiveChatOverride | null,
  frozenKeys: Map<string, number> | null,
): SidebarCustomOrder {
  return {
    base,
    // Server timestamps, so a skewed device clock can't misfile new sessions.
    since: rows.reduce((latest, row) => Math.max(latest, row.created_at, row.updated_at), 0),
    ids: [
      ...new Set(
        sortConversations(rows, activeOverride, frozenKeys, sidebarSortBy(base)).map(customOrderId),
      ),
    ],
  };
}

/**
 * Move `fromId` into `toId`'s slot, or return null for a no-op. Unloaded saved
 * rows keep their slots. Positions are saved through the deepest row the move
 * touches, so the history below it keeps following the base order.
 */
export function moveCustomOrder(
  order: SidebarCustomOrder,
  rows: Conversation[],
  fromId: string,
  toId: string,
  activeOverride: ActiveChatOverride | null,
  frozenKeys: Map<string, number> | null,
  edge?: "before" | "after",
): SidebarCustomOrder | null {
  const orderIds = new Map(rows.map((row) => [row.id, customOrderId(row)]));
  const savedIds = [...new Set(order.ids.map((id) => orderIds.get(id) ?? id))];
  const custom = customSortOrder({ ...order, ids: savedIds });
  const seen = new Set<string>();
  const unsaved = orderSessionFamilies(
    sortConversations(
      rows.filter((row) => !custom.positions.has(customOrderId(row))),
      activeOverride,
      frozenKeys,
      sidebarSortBy(order.base),
      custom,
    ),
  ).filter((row) => {
    const id = customOrderId(row);
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
  const newIds = unsaved.filter((row) => row.created_at > order.since).map(customOrderId);
  const sequence = [
    ...newIds,
    ...savedIds,
    ...unsaved.filter((row) => row.created_at <= order.since).map(customOrderId),
  ];
  const from = sequence.indexOf(orderIds.get(fromId) ?? fromId);
  const to = sequence.indexOf(orderIds.get(toId) ?? toId);
  if (from < 0 || to < 0) return null;
  const source = edge && rows.find((row) => row.id === fromId);
  if (source && isIndentedSibling(source)) {
    // Insert a new root slot only after computing the family's original position.
    // The leaving child may supply its family's most recent activity timestamp.
    const slot = to + Number(edge === "after");
    sequence.splice(slot, 0, fromId);
    const end = Math.max(newIds.length + savedIds.length, from + 1, slot) + 1;
    const family = source.family!.id;
    const members = order.members?.[family];
    return {
      ...order,
      ids: sequence.slice(0, end),
      ...(members && {
        members: { ...order.members, [family]: members.filter((id) => id !== fromId) },
      }),
    };
  }
  if (from === to) return null;
  const savedEnd = Math.max(newIds.length + savedIds.length, from + 1, to + 1);
  const slot = edge ? to - Number(from < to) + Number(edge === "after") : to;
  if (slot === from) return null;
  return { ...order, ids: arrayMove(sequence, from, slot).slice(0, savedEnd) };
}

export function moveMemberOrder(
  order: SidebarCustomOrder,
  rows: Conversation[],
  fromId: string,
  toId: string,
  edge: "before" | "after",
  activeOverride: ActiveChatOverride | null,
  frozenKeys: Map<string, number> | null,
): SidebarCustomOrder | null {
  const source = rows.find((row) => row.id === fromId);
  const target = rows.find((row) => row.id === toId);
  if (
    !source ||
    !isSavedSession(source) ||
    !target?.family ||
    !isIndentedSibling(target) ||
    !isSavedSession(target) ||
    fromId === toId
  )
    return null;
  const family = target.family.id;
  const siblings = sortConversations(
    rows.filter((row) => row.family?.id === family && isSavedSession(row)),
    activeOverride,
    frozenKeys,
    sidebarSortBy(order.base),
    customSortOrder(order),
  ).filter(isIndentedSibling);
  if (source.family?.id === family) {
    const from = siblings.indexOf(source);
    const to = siblings.indexOf(target);
    if (from < 0 || to < 0 || from === to + (edge === "after" ? 1 : -1)) return null;
  }
  const members = { ...order.members };
  const sequence = [
    ...new Set([...(members[family] ?? []), ...siblings.map((row) => row.id)]),
  ].filter((id) => id !== fromId);
  const to = sequence.indexOf(toId);
  sequence.splice(to + Number(edge === "after"), 0, fromId);
  if (source.family && source.family.id !== family && members[source.family.id]) {
    members[source.family.id] = members[source.family.id].filter((id) => id !== fromId);
  }
  members[family] = sequence;
  return {
    ...order,
    ids: source.family ? order.ids : order.ids.filter((id) => id !== fromId),
    members,
  };
}

/**
 * Save each fork directly below its source, as dragging it down onto the
 * source would, when one list and group hold both. Best effort: other forks
 * keep their slot. Null when no fork moves.
 */
export function placeForksBelowSources(
  order: SidebarCustomOrder,
  rows: Conversation[],
  lists: readonly Conversation[][],
  groupTitles: ReadonlyMap<string, string> | null,
  forkSources: ReadonlyMap<string, string>,
  activeOverride: ActiveChatOverride | null,
  frozenKeys: Map<string, number> | null,
): SidebarCustomOrder | null {
  let placed = order;
  for (const [forkId, sourceId] of forkSources) {
    const fork = rows.find((row) => row.id === forkId);
    const source = rows.find((row) => row.id === sourceId);
    if (!fork || !source || placed.ids.includes(forkId)) continue;
    // A fork no newer than Custom's cutoff sorts as history; leave it to those rules.
    if (fork.created_at <= order.since) continue;
    const sameList = lists.some(
      (list) => list.some((row) => row.id === forkId) && list.some((row) => row.id === sourceId),
    );
    if (!sameList || groupTitles?.get(forkId) !== groupTitles?.get(sourceId)) continue;
    const moved = moveCustomOrder(placed, rows, forkId, sourceId, activeOverride, frozenKeys);
    // The drop lands a fork from above right below the source's slot, but one
    // already below it (behind a row from the same second) above; skip that one.
    const slot = moved?.ids.indexOf(customOrderId(fork)) ?? -1;
    if (moved && slot > 0 && moved.ids[slot - 1] === customOrderId(source)) placed = moved;
  }
  return placed === order ? null : placed;
}

/** Status groups, in the order the grouped sidebar renders them. */
export const STATUS_BUCKETS = ["Needs attention", "Unread", "Working", "Draft", "Done"] as const;
export type StatusBucket = (typeof STATUS_BUCKETS)[number];

/** What a session needs from the viewer. `unseen` / `hasDraft` come from client stores. */
export function statusBucket(c: Conversation, unseen: boolean, hasDraft: boolean): StatusBucket {
  const parkedInTerminal = c.status === "running" && Boolean(c.blocked_on);
  if ((c.pending_elicitations_count ?? 0) > 0 || c.status === "failed" || parkedInTerminal) {
    return "Needs attention";
  }
  if (c.status === "running" || c.background_work_running) return "Working";
  if (unseen) return "Unread";
  if (hasDraft) return "Draft";
  return "Done";
}

export const DATE_BUCKETS = [
  "today",
  "yesterday",
  "in the last 7 days",
  "in the last 30 days",
  "earlier",
] as const;
export type DateBucket = (typeof DATE_BUCKETS)[number];

/** Bucket a timestamp (unix seconds) by local calendar day relative to `now`. */
export function dateBucket(timestamp: number, now: Date): DateBucket {
  // Local midnights via the Date constructor, so DST days aren't an hour off.
  const midnight = (daysAgo: number) =>
    new Date(now.getFullYear(), now.getMonth(), now.getDate() - daysAgo).getTime();
  const at = timestamp * 1000;
  if (at >= midnight(0)) return "today";
  if (at >= midnight(1)) return "yesterday";
  if (at >= midnight(7)) return "in the last 7 days";
  if (at >= midnight(30)) return "in the last 30 days";
  return "earlier";
}

/**
 * Split `rows` into groups in `order`, keeping input order within each
 * group. A row with no key (or one outside `order`) lands in the last group
 * rather than vanishing.
 */
export function groupConversations<K extends string>(
  rows: readonly Conversation[],
  keyOf: (c: Conversation) => K | undefined,
  order: readonly K[],
  keepEmpty?: K,
): { title: K; conversations: Conversation[] }[] {
  const byKey = new Map<K, Conversation[]>(order.map((key) => [key, []]));
  const fallback = byKey.get(order[order.length - 1]);
  for (const row of rows) {
    const key = keyOf(row);
    const bucket = (key !== undefined && byKey.get(key)) || fallback;
    bucket?.push(row);
  }
  return order.flatMap((title) => {
    const conversations = byKey.get(title) ?? [];
    return conversations.length > 0 || title === keepEmpty ? [{ title, conversations }] : [];
  });
}

// Decide the next `activeOverride` value given the current route and
// loaded conversations. Pulled out so the freeze behavior can be
// unit-tested without driving a React render.
export function computeNextActiveOverride(
  activeId: string | undefined,
  conversations: readonly Conversation[],
  previous: ActiveChatOverride | null,
): ActiveChatOverride | null {
  if (!activeId) return null;
  // Already frozen for this chat — return the same reference so callers
  // can use reference equality to skip a state update.
  if (previous?.id === activeId) return previous;
  const active = conversations.find((c) => c.id === activeId);
  // Active id is set but the conversation hasn't loaded into the page
  // yet. Drop any prior override (we've left that chat) and wait — the
  // effect will re-run once the list arrives.
  if (!active) return null;
  return { id: activeId, updatedAt: active.updated_at };
}

// A bare 32-char lowercase-hex conversation id — the shape the API returns now
// that ids are stored as 16-byte binary uuids (legacy prefixes dropped).
const BARE_CONVERSATION_ID_RE = /^[0-9a-f]{32}$/i;

// Reduce a possibly-legacy conversation id to the bare hex form the server now
// emits: drop dashes and any legacy prefix (``conv_``/``ag_``/…) and keep the
// trailing 32 hex chars, mirroring the id-to-binary DB migration's transform.
// A value that isn't a uuid tail (hand-crafted junk) is returned unchanged.
export function bareConversationId(id: string): string {
  const tail = id.replace(/-/g, "").slice(-32);
  return BARE_CONVERSATION_ID_RE.test(tail) ? tail.toLowerCase() : id;
}

// Migrate stored pin ids to the bare-hex form, dropping duplicates that collapse
// together (a legacy ``conv_<hex>`` and its bare twin). Legacy pins were
// persisted in localStorage keyed by the conversation id, so ids pinned before
// the id-to-binary migration still carry the old prefix. Applied when reading
// those legacy pins for the one-time push up to server-side labels, so a
// returning user's pins map to the bare ids the API now returns.
export function migratePinnedConversationIds(ids: readonly string[]): string[] {
  const seen = new Set<string>();
  const migrated: string[] = [];
  for (const id of ids) {
    const bare = bareConversationId(id);
    if (seen.has(bare)) continue;
    seen.add(bare);
    migrated.push(bare);
  }
  return migrated;
}

// Drop conversations whose id already appeared, keeping the first occurrence.
// The server pinned list and the paginated list overlap (a pinned session is
// usually in both); merging them would otherwise render the row twice.
export function dedupeConversationsById(conversations: readonly Conversation[]): Conversation[] {
  const seen = new Set<string>();
  const deduped: Conversation[] = [];
  for (const conversation of conversations) {
    if (seen.has(conversation.id)) continue;
    seen.add(conversation.id);
    deduped.push(conversation);
  }
  return deduped;
}

// Order pinned conversations by when they were pinned, not by `updated_at` —
// a pinned session holds its slot even when a new message bumps its
// `updated_at`. The `omnigent.pinned` label value is the epoch-ms pin time,
// or a value between two neighbours once the user drags to reorder (see
// `pinOrderWrites`); sort ascending so a freshly pinned session lands at the
// bottom. A missing/unparseable value sinks to the bottom, stably.
export function orderByPinnedTimestamp(conversations: readonly Conversation[]): Conversation[] {
  const pinnedAt = (c: Conversation): number => {
    const ms = pinnedSortValue(c);
    return Number.isFinite(ms) ? ms : Number.MAX_SAFE_INTEGER;
  };
  return [...conversations].sort((a, b) => pinnedAt(a) - pinnedAt(b));
}

// A pinned family member sorts by the family's pin time; NaN when there's no value.
function pinnedSortValue(c: Conversation): number {
  const raw =
    c.family?.pinned_at ?? (!isIndentedSibling(c) ? c.labels?.[PINNED_LABEL_KEY] : undefined);
  return raw ? Number(raw) : NaN;
}

/** A pin label rewrite: the new `omnigent.pinned` sort value for one session. */
export interface PinOrderWrite {
  id: string;
  pinnedAt: number;
}

/** A pinned family moves as one unit; nested rows only provide context. */
export function isPinOrderUnit(conversation: Conversation): boolean {
  return (
    !conversation.family ||
    (conversation.family.representative_id === conversation.id && isSessionPinned(conversation))
  );
}

/**
 * The pin label writes that move `fromId` into `toId`'s slot of the (already
 * pin-ordered) Pinned list. A `fromId` that isn't pinned yet is inserted just
 * above `toId`, or just below it with `below`. The label value is the list's
 * sort key, so a move normally rewrites only the moved session, to a value
 * between its new neighbours. When there's no room between them (equal or
 * missing values), every pin is renumbered from the lowest existing value (rows
 * already at their new value are skipped). Returns `[]` for a no-op.
 */
export function pinOrderWrites(
  rows: readonly Conversation[],
  fromId: string,
  toId: string,
  below = false,
): PinOrderWrite[] {
  const pinned = rows.filter(isPinOrderUnit);
  const from = pinned.findIndex((c) => c.id === fromId);
  const target = pinned.findIndex((c) => c.id === toId);
  if (target < 0 || from === target) return [];
  const to = from < 0 && below ? target + 1 : target;
  const moved = [...pinned];
  const [row] = from < 0 ? [{ id: fromId } as Conversation] : moved.splice(from, 1);
  moved.splice(to, 0, row);
  const value = (c: Conversation | undefined): number => (c ? pinnedSortValue(c) : NaN);
  const prev = value(moved[to - 1]);
  const next = value(moved[to + 1]);
  let pinnedAt = prev + (next - prev) / 2;
  if (to === 0) pinnedAt = next - 1;
  else if (to === moved.length - 1) pinnedAt = prev + 1;
  if (
    Number.isFinite(pinnedAt) &&
    (to === 0 || pinnedAt > prev) &&
    (to === moved.length - 1 || pinnedAt < next)
  ) {
    return [{ id: fromId, pinnedAt }];
  }
  // Renumber from the lowest existing value, unless it's too large to count up
  // from in distinct steps; then use a range just below now, so a later pin
  // (stamped `Date.now()`) still lands at the bottom.
  const finite = pinned.map(value).filter(Number.isFinite);
  const lowest = finite.length > 0 ? Math.min(...finite) : NaN;
  const base =
    Math.abs(lowest) + moved.length <= Number.MAX_SAFE_INTEGER ? lowest : Date.now() - moved.length;
  // Skip rows that already hold their renumbered value.
  return moved
    .map((c, index) => ({ id: c.id, pinnedAt: base + index }))
    .filter((w, index) => value(moved[index]) !== w.pinnedAt);
}

/**
 * The pin label writes that put a not-yet-pinned `fromId` at the bottom of the
 * (already pin-ordered) Pinned list, numbered past the highest value any shown
 * row sorts by, including a family member shown without its representative.
 * Rows with no value sort last, so they're numbered first, in their shown
 * order; no existing row changes place. Returns `[]` (a plain pin) when there's
 * nothing to number past, or the values are too large to step past.
 */
export function appendPinWrites(rows: readonly Conversation[], fromId: string): PinOrderWrite[] {
  const values = rows.map(pinnedSortValue);
  const finite = values.filter(Number.isFinite);
  // A nested family row can't take a value without splitting it out of its
  // family, so when one has none the new pin stays above the unvalued rows.
  const unvalued = rows.filter((_, index) => !Number.isFinite(values[index]));
  const renumber = unvalued.every(isPinOrderUnit) ? unvalued : [];
  if (finite.length === 0 && renumber.length === 0) return [];
  const start = finite.length > 0 ? Math.max(...finite) + 1 : Date.now() - renumber.length;
  if (start + renumber.length > Number.MAX_SAFE_INTEGER) return [];
  return [...renumber, { id: fromId }].map(({ id }, index) => ({ id, pinnedAt: start + index }));
}

// ── Drag-and-drop ────────────────────────────────────────────────────────────

/** The session being dragged: its id, the project it's currently filed under
    (`null` when it lives in the flat list, outside any project), and whether
    it's already pinned. */
export interface SidebarDragSource {
  id: string;
  project: string | null;
  isPinned: boolean;
}

/** What a row was dropped onto. A project folder files the session into that
    project; the "ungroup" zone removes it from its project; the "pin" zone
    pins it (which moves it out of its project via pin-precedence). `null` is a
    drop that landed on nothing droppable (e.g. "Shared with me", which is
    never a target — sessions can't be filed there). */
export type SidebarDropTarget =
  | { type: "project"; name: string }
  | { type: "ungroup" }
  | { type: "pin" }
  | { type: "pin-order"; id: string }
  | null;

/** The action a drop resolves to. `move` files the session into a project;
    `ungroup` removes it from its current project (the caller still confirms
    when it's the project's last member); `pin` pins it (pin-precedence then
    floats it into the Pinned section); `unpin` just unpins it (so it leaves
    Pinned and falls back to its project / the flat list); `none` is a no-op.

    `move`/`ungroup` carry an `unpin` flag: a PINNED session is shown in the
    Pinned section regardless of its project label, so moving/unfiling it has no
    visible effect until it's also unpinned. Dragging a pinned row onto a
    project / Chats therefore unpins it too, so it actually lands where dropped
    (this is why a pinned session previously appeared "stuck" in Pinned). */
export type SidebarDropAction =
  | { kind: "move"; project: string; unpin: boolean }
  | { kind: "ungroup"; project: string; unpin: boolean }
  | { kind: "pin"; targetId?: string }
  | { kind: "unpin" }
  | { kind: "reorder-pin"; targetId: string }
  | { kind: "none" };

/**
 * Pure resolution of a sidebar drag-and-drop: given the dragged session and the
 * target it was released over, decide whether to file it into a project, remove
 * it from its project, pin/unpin it, or do nothing. Kept side-effect-free so the
 * routing is unit-testable independent of dnd-kit and the mutation hooks.
 *
 * - Dropped on a project folder it isn't already in → `move` (+`unpin` if pinned).
 * - Dropped on its OWN folder → `none`, unless pinned (then `move` to re-reveal
 *   it in that folder by unpinning — no visible change otherwise).
 * - Dropped on the ungroup zone while filed → `ungroup` (+`unpin` if pinned).
 * - Dropped on the ungroup zone while unfiled → `unpin` if pinned, else `none`.
 * - Dropped on the pin zone while not already pinned → `pin`.
 * - Dropped on the pin zone while already pinned → `none`.
 * - Dropped on another pinned row while pinned → `reorder-pin`; while unpinned →
 *   `pin` with that row as `targetId`, so it's pinned into that slot.
 * - Dropped on nothing → `none`.
 */
export function resolveSidebarDrop(
  source: SidebarDragSource,
  target: SidebarDropTarget,
): SidebarDropAction {
  if (!target) return { kind: "none" };
  if (target.type === "project") {
    // Same project, not pinned → nothing to do. Same project but pinned → the
    // session is hidden up in Pinned, so re-file it (a no-op label write) and
    // unpin so it drops into this folder.
    if (target.name === source.project && !source.isPinned) return { kind: "none" };
    return { kind: "move", project: target.name, unpin: source.isPinned };
  }
  if (target.type === "pin") {
    // Pinning an already-pinned session is a no-op; otherwise pin it (the list
    // floats pinned sessions out of their project into the Pinned section).
    return source.isPinned ? { kind: "none" } : { kind: "pin" };
  }
  if (target.type === "pin-order") {
    if (!source.isPinned) return { kind: "pin", targetId: target.id };
    return target.id === source.id
      ? { kind: "none" }
      : { kind: "reorder-pin", targetId: target.id };
  }
  // Ungroup (dropped on "Chats" / the fallback strip): land it in the flat list.
  if (source.project) return { kind: "ungroup", project: source.project, unpin: source.isPinned };
  // No project label: only meaningful if pinned (unpin → it drops into Chats).
  return source.isPinned ? { kind: "unpin" } : { kind: "none" };
}

/**
 * Whether the Sessions list accepts a dragged session: a filed one (ungroup) or
 * a pinned one (unpin). Grouped views already list filed sessions in place, so
 * there it only unpins a pin that has no project to lose.
 */
export function sessionsListAcceptsDrop(source: SidebarDragSource, grouped: boolean): boolean {
  return grouped ? source.isPinned && !source.project : !!source.project || source.isPinned;
}
