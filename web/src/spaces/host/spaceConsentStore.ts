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
  /** The capabilities the revision on screen has been granted. */
  capabilities: readonly string[];
}

interface RememberedEntry {
  revisionId: string;
  at: number;
  /** The capabilities the revision had when the viewer allowed it; absent in older entries. */
  capabilities?: string[];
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
  return (
    typeof entry.revisionId === "string" &&
    typeof entry.at === "number" &&
    (entry.capabilities === undefined ||
      (Array.isArray(entry.capabilities) &&
        entry.capabilities.every((item) => typeof item === "string")))
  );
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
  if (entry.revisionId === scope.revisionId) return true;
  // In a space they own, the viewer's Allow covers a new revision that asks for nothing more than
  // the one they allowed. An entry stored without its capabilities can't show that, so it asks
  // again; elsewhere a new revision, which someone else may have published, always asks again.
  const allowed = entry.capabilities;
  return (
    scope.ownsSpace &&
    allowed !== undefined &&
    scope.capabilities.every((capability) => allowed.includes(capability))
  );
}

/** Stores the viewer's Allow for this scope and revision, keeping the newest entries. */
export function rememberSpaceConsent(scope: SpaceConsentScope): void {
  const revocation = revocationKey(scope.kind, scope.viewerId, scope.spaceId);
  // A stored value that can't be read is replaced, so one bad write doesn't stop remembering.
  let map = readMap() ?? {};
  // Allows this tab revoked but storage kept stay forgotten: only this scope is allowed again.
  if (revokedInThisTab.has(revocation)) {
    map = withoutKeys(map, keysIn(map, scope.kind, scope.viewerId, scope.spaceId));
  }
  map[scopeKey(scope)] = {
    revisionId: scope.revisionId,
    at: Date.now(),
    capabilities: [...scope.capabilities].sort(),
  };
  const kept = Object.entries(map)
    .sort(([, left], [, right]) => right.at - left.at)
    .slice(0, MAX_ENTRIES);
  // Until the cleaned map is stored, the stale Allows are still there, so the tab keeps ignoring
  // them; the page that asked keeps its own answer for its page load.
  if (writeMap(Object.fromEntries(kept))) revokedInThisTab.delete(revocation);
}

/** The stored keys of a kind, viewer and space, whatever project they name. */
function matchingKeys(kind: SpaceConsentKind, viewerId: string, spaceId: string): string[] {
  const map = readMap();
  return map === null ? [] : keysIn(map, kind, viewerId, spaceId);
}

/** The keys in *map* of a kind, viewer and space, whatever project they name. */
function keysIn(
  map: RememberedMap,
  kind: SpaceConsentKind,
  viewerId: string,
  spaceId: string,
): string[] {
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
