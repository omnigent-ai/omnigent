// Remembers the viewer's Allow for a space's reads of their sessions and project tickets, in this
// browser only.

export type SpaceConsentKind = "sessions" | "tickets";

export interface SpaceConsentScope {
  kind: SpaceConsentKind;
  /** Space.viewer_principal_id: the viewer with their account registration, not the username. */
  viewerId: string;
  spaceId: string;
  /** Tickets only: the project whose Home shows the space. */
  projectId?: string;
  /** The revision on screen. */
  revisionId: string;
  /** Whether the viewer owns the space: only then does an Allow carry over to new revisions. */
  ownsSpace: boolean;
}

interface RememberedEntry {
  revisionId: string;
  at: number;
}

type RememberedMap = Record<string, RememberedEntry>;

const STORAGE_KEY = "omnigent.spaces.consent.v1";
const MAX_ENTRIES = 200;

// JSON keeps ids that contain separators from colliding.
function entryKey(
  kind: SpaceConsentKind,
  viewerId: string,
  spaceId: string,
  projectId: string | null,
): string {
  return JSON.stringify([kind, viewerId, spaceId, projectId]);
}

function scopeKey(scope: SpaceConsentScope): string {
  return entryKey(scope.kind, scope.viewerId, scope.spaceId, scope.projectId ?? null);
}

function isRememberedEntry(value: unknown): value is RememberedEntry {
  if (typeof value !== "object" || value === null) return false;
  const entry = value as Record<string, unknown>;
  return typeof entry.revisionId === "string" && typeof entry.at === "number";
}

/** The stored map, or null when storage is unavailable or its value is not a map. */
function readMap(): RememberedMap | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw === null) return {};
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
    const map: RememberedMap = {};
    for (const [key, value] of Object.entries(parsed)) {
      if (isRememberedEntry(value)) map[key] = value;
    }
    return map;
  } catch {
    return null;
  }
}

function withoutKeys(map: RememberedMap, keys: string[]): RememberedMap {
  const dropped = new Set(keys);
  return Object.fromEntries(Object.entries(map).filter(([key]) => !dropped.has(key)));
}

/** Whether the map was stored. A failed write leaves the previous value in place. */
function writeMap(map: RememberedMap): boolean {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(map));
    return true;
  } catch {
    return false;
  }
}

// Allows this tab was told to forget but could not remove from storage: never used here again.
const revokedInThisTab = new Set<string>();

function revocationKey(kind: SpaceConsentKind, viewerId: string, spaceId: string): string {
  return JSON.stringify([kind, viewerId, spaceId]);
}

/** Whether the viewer's Allow for this scope is stored and still covers its revision. */
export function isSpaceConsentRemembered(scope: SpaceConsentScope): boolean {
  if (revokedInThisTab.has(revocationKey(scope.kind, scope.viewerId, scope.spaceId))) return false;
  const entry = readMap()?.[scopeKey(scope)];
  if (entry === undefined) return false;
  // In a space they own, the viewer's Allow covers its new revisions too; elsewhere a new
  // revision, which someone else may have published, asks again.
  return entry.revisionId === scope.revisionId || scope.ownsSpace;
}

/** Stores the viewer's Allow for this scope and revision, keeping the newest entries. */
export function rememberSpaceConsent(scope: SpaceConsentScope): void {
  // A stored value that can't be read is replaced, so one bad write doesn't stop remembering.
  const map = readMap() ?? {};
  map[scopeKey(scope)] = { revisionId: scope.revisionId, at: Date.now() };
  revokedInThisTab.delete(revocationKey(scope.kind, scope.viewerId, scope.spaceId));
  const kept = Object.entries(map)
    .sort(([, left], [, right]) => right.at - left.at)
    .slice(0, MAX_ENTRIES);
  writeMap(Object.fromEntries(kept));
}

/** The stored keys of a kind, viewer and space, whatever project they name. */
function matchingKeys(kind: SpaceConsentKind, viewerId: string, spaceId: string): string[] {
  const map = readMap();
  if (map === null) return [];
  return Object.keys(map).filter((key) => {
    try {
      const parts: unknown = JSON.parse(key);
      return (
        Array.isArray(parts) && parts[0] === kind && parts[1] === viewerId && parts[2] === spaceId
      );
    } catch {
      return false;
    }
  });
}

/** Whether an Allow is stored for the viewer's space, for any project and revision. */
export function hasRememberedSpaceConsent(
  kind: SpaceConsentKind,
  viewerId: string,
  spaceId: string,
): boolean {
  if (revokedInThisTab.has(revocationKey(kind, viewerId, spaceId))) return false;
  return matchingKeys(kind, viewerId, spaceId).length > 0;
}

/**
 * Removes the stored Allow for the viewer's space in every project. When storage refuses the
 * write it drops every remembered Allow instead, and failing that stops using them in this tab.
 * Returns false when the Allow may still be stored for other tabs and later page loads.
 */
export function forgetSpaceConsentEverywhere(
  kind: SpaceConsentKind,
  viewerId: string,
  spaceId: string,
): boolean {
  const map = readMap();
  const keys = matchingKeys(kind, viewerId, spaceId);
  if (map !== null && keys.length === 0) return true;
  if (map !== null && writeMap(withoutKeys(map, keys))) return true;
  try {
    window.localStorage.removeItem(STORAGE_KEY);
    if (window.localStorage.getItem(STORAGE_KEY) === null) return true;
  } catch {
    // Fall through: this tab, at least, asks again.
  }
  revokedInThisTab.add(revocationKey(kind, viewerId, spaceId));
  return false;
}
