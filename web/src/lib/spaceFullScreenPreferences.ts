// Full-screen modes the viewer last chose for spaces, kept in this browser so they survive reloads
// and new tabs. Two scopes: a space on its own (the Spaces menu and space links use it), and a
// space as one session's side panel shows it (that session's panel uses it).
//
// Stored under one key as JSON:
//   {"version":1,
//    "spaces":[{"space":"<id>","fullScreen":true}],
//    "sessionSpaces":[{"session":"<id>","space":"<id>","fullScreen":false}]}
// Each list keeps its most recent entries: past its limit the least recently written are dropped.
// A missing, unreadable or malformed entry falls back to the defaults, and a failed write only
// loses the preference.

export const SPACE_FULL_SCREEN_STORAGE_KEY = "omnigent:space-full-screen";
export const MAX_REMEMBERED_SPACES = 200;
export const MAX_REMEMBERED_SESSION_SPACES = 500;

const STORAGE_VERSION = 1;

/** A space's mode in one session's side panel. */
export interface SessionSpaceFullScreen {
  sessionId: string;
  spaceId: string;
  fullScreen: boolean;
}

/** The remembered modes: a space's by space ID, a session's by {@link sessionSpaceKey}. */
export interface SpaceFullScreenModes {
  spaces: Map<string, boolean>;
  sessionSpaces: Map<string, SessionSpaceFullScreen>;
}

/** The key of one session's mode for a space. The JSON form can't collide, whatever the IDs. */
export function sessionSpaceKey(sessionId: string, spaceId: string): string {
  return JSON.stringify([sessionId, spaceId]);
}

export function emptySpaceFullScreenModes(): SpaceFullScreenModes {
  return { spaces: new Map(), sessionSpaces: new Map() };
}

/**
 * `map` with `key` set to `value` as its most recent entry, dropping the least recent entries
 * past `limit`. The map it returns is a new one; `map` is left as it was.
 */
export function rememberMostRecent<T>(
  map: Map<string, T>,
  key: string,
  value: T,
  limit: number,
): Map<string, T> {
  const next = new Map(map);
  next.delete(key);
  next.set(key, value);
  while (next.size > limit) {
    const oldest = next.keys().next();
    if (oldest.done) break;
    next.delete(oldest.value);
  }
  return next;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The entries of a stored list that `read` accepts, most recent last, at most `limit` of them. */
function parseEntries<T>(
  list: unknown,
  limit: number,
  read: (entry: Record<string, unknown>) => { key: string; value: T } | null,
): Map<string, T> {
  let map = new Map<string, T>();
  if (!Array.isArray(list)) return map;
  for (const item of list) {
    if (!isRecord(item)) continue;
    const entry = read(item);
    if (entry !== null) map = rememberMostRecent(map, entry.key, entry.value, limit);
  }
  return map;
}

/** The remembered modes in this browser, or none when storage can't be read. */
export function readSpaceFullScreenModes(): SpaceFullScreenModes {
  try {
    const raw = window.localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY);
    if (raw === null) return emptySpaceFullScreenModes();
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed) || parsed.version !== STORAGE_VERSION) {
      return emptySpaceFullScreenModes();
    }
    return {
      spaces: parseEntries(parsed.spaces, MAX_REMEMBERED_SPACES, (entry) =>
        typeof entry.space === "string" && typeof entry.fullScreen === "boolean"
          ? { key: entry.space, value: entry.fullScreen }
          : null,
      ),
      sessionSpaces: parseEntries(parsed.sessionSpaces, MAX_REMEMBERED_SESSION_SPACES, (entry) => {
        if (
          typeof entry.session !== "string" ||
          typeof entry.space !== "string" ||
          typeof entry.fullScreen !== "boolean"
        ) {
          return null;
        }
        const mode = {
          sessionId: entry.session,
          spaceId: entry.space,
          fullScreen: entry.fullScreen,
        };
        return { key: sessionSpaceKey(mode.sessionId, mode.spaceId), value: mode };
      }),
    };
  } catch {
    // Unreadable or malformed storage falls back to the defaults.
    return emptySpaceFullScreenModes();
  }
}

/**
 * Stores the remembered modes. Empty modes remove the key, so a fresh browser stores nothing.
 */
export function writeSpaceFullScreenModes(modes: SpaceFullScreenModes): void {
  try {
    if (modes.spaces.size === 0 && modes.sessionSpaces.size === 0) {
      window.localStorage.removeItem(SPACE_FULL_SCREEN_STORAGE_KEY);
      return;
    }
    const stored = {
      version: STORAGE_VERSION,
      spaces: [...modes.spaces].map(([space, fullScreen]) => ({ space, fullScreen })),
      sessionSpaces: [...modes.sessionSpaces.values()].map((mode) => ({
        session: mode.sessionId,
        space: mode.spaceId,
        fullScreen: mode.fullScreen,
      })),
    };
    window.localStorage.setItem(SPACE_FULL_SCREEN_STORAGE_KEY, JSON.stringify(stored));
  } catch {
    // Storage that is full or blocked only loses the preference.
  }
}
