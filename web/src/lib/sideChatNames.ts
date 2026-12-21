// User-chosen side-chat tab names, stored per signed-in account under a key of
// their own: another account in the same browser profile never sees them, and a
// client that rewrites the whole workspace store can't erase them.

const KEY_PREFIX = "omnigent:side-chat-names:";
// Sessions whose names are kept; the least-recently-named go first.
const MAX_SESSIONS = 100;

type Store = { id: string; names: Record<string, string> }[];

/** The storage key holding `userId`'s side-chat names. */
export function sideChatNamesKey(userId: string): string {
  return `${KEY_PREFIX}${userId}`;
}

/** The non-blank string entries of a stored id → name map. */
function sanitizeNames(value: unknown): Record<string, string> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return {};
  // fromEntries keeps a stored `__proto__` key an ordinary entry.
  return Object.fromEntries(
    Object.entries(value).filter(
      (entry): entry is [string, string] =>
        entry[0] !== "" && typeof entry[1] === "string" && entry[1].trim() !== "",
    ),
  );
}

function readStore(userId: string): Store {
  try {
    const parsed: unknown = JSON.parse(
      window.localStorage.getItem(sideChatNamesKey(userId)) ?? "[]",
    );
    if (!Array.isArray(parsed)) return [];
    return parsed.flatMap((item: unknown) => {
      if (typeof item !== "object" || item === null) return [];
      const { id, names } = item as Record<string, unknown>;
      return typeof id === "string" ? [{ id, names: sanitizeNames(names) }] : [];
    });
  } catch {
    return [];
  }
}

/** `userId`'s side-chat names in one session, keyed by tab id; empty when signed out. */
export function readSideChatNames(
  userId: string | null,
  conversationId: string,
): Record<string, string> {
  if (!userId || typeof window === "undefined") return {};
  return readStore(userId).find((entry) => entry.id === conversationId)?.names ?? {};
}

/** Replace `userId`'s names in one session; false when storage refused the write. */
export function saveSideChatNames(
  userId: string,
  conversationId: string,
  names: Record<string, string>,
): boolean {
  if (typeof window === "undefined") return false;
  const store = readStore(userId).filter((entry) => entry.id !== conversationId);
  if (Object.keys(names).length > 0) store.push({ id: conversationId, names });
  try {
    const key = sideChatNamesKey(userId);
    if (store.length === 0) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, JSON.stringify(store.slice(-MAX_SESSIONS)));
    return true;
  } catch {
    return false;
  }
}
