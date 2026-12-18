// Remembers the full-screen mode per space (in every session) and per session's panel. Each list
// keeps its most recently written entries and drops the least recently written past its limit.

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

/** `map` keeping only its `limit` most recent entries. Returns `map` itself when it fits. */
export function trimMostRecent<T>(map: Map<string, T>, limit: number): Map<string, T> {
  if (map.size <= limit) return map;
  const trimmed = new Map(map);
  for (const key of [...trimmed.keys()].slice(0, trimmed.size - limit)) trimmed.delete(key);
  return trimmed;
}

/**
 * The remembered modes in this browser. Missing or malformed storage reads as nothing remembered;
 * `null` means storage itself could not be read, so the caller keeps what it has.
 */
export function readSpaceFullScreenModes(): SpaceFullScreenModes | null {
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(SPACE_FULL_SCREEN_STORAGE_KEY);
  } catch {
    return null;
  }
  try {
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
    // Malformed content falls back to the defaults.
    return emptySpaceFullScreenModes();
  }
}

/**
 * Stores the remembered modes, each list trimmed to its limit. Empty modes remove the key. Returns
 * false when storage refused the write, so the caller keeps the modes in memory only.
 */
export function writeSpaceFullScreenModes(modes: SpaceFullScreenModes): boolean {
  const spaces = trimMostRecent(modes.spaces, MAX_REMEMBERED_SPACES);
  const sessionSpaces = trimMostRecent(modes.sessionSpaces, MAX_REMEMBERED_SESSION_SPACES);
  try {
    if (spaces.size === 0 && sessionSpaces.size === 0) {
      window.localStorage.removeItem(SPACE_FULL_SCREEN_STORAGE_KEY);
      return true;
    }
    const stored = {
      version: STORAGE_VERSION,
      spaces: [...spaces].map(([space, fullScreen]) => ({ space, fullScreen })),
      sessionSpaces: [...sessionSpaces.values()].map((mode) => ({
        session: mode.sessionId,
        space: mode.spaceId,
        fullScreen: mode.fullScreen,
      })),
    };
    window.localStorage.setItem(SPACE_FULL_SCREEN_STORAGE_KEY, JSON.stringify(stored));
    return true;
  } catch {
    return false;
  }
}
