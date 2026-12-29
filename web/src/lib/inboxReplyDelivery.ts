// Replies the source session accepted whose Inbox item is not closed yet, kept
// per device so a reload still knows to retry only the close, never the send.
// Entries are dropped when the item closes; the list is also capped and aged so
// an item that never closes can't leave them behind.

const STORAGE_KEY = "omnigent:inbox-reply-delivered";
const MAX_ENTRIES = 100;
const MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;

interface DeliveredReply {
  itemId: string;
  index: number;
  at: number;
}

function read(now: number): DeliveredReply[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const parsed: unknown = raw === null ? [] : JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is DeliveredReply =>
        typeof entry?.itemId === "string" &&
        Number.isInteger(entry.index) &&
        typeof entry.at === "number" &&
        now - entry.at < MAX_AGE_MS,
    );
  } catch {
    return [];
  }
}

function write(entries: DeliveredReply[]): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entries.slice(-MAX_ENTRIES)));
  } catch {
    // Without storage the marker lasts only as long as the page.
  }
}

/** The action index of an item's delivered-but-unclosed reply, read fresh from storage. */
export function deliveredReplyIndex(itemId: string, now = Date.now()): number | undefined {
  return read(now).find((entry) => entry.itemId === itemId)?.index;
}

/** Remember that *itemId*'s reply for action *index* was accepted. */
export function markReplyDelivered(itemId: string, index: number, now = Date.now()): void {
  if (typeof window === "undefined") return;
  write([...read(now).filter((entry) => entry.itemId !== itemId), { itemId, index, at: now }]);
}

/** Forget the delivered reply of each of *itemIds*, once those items are closed. */
export function clearDeliveredReplies(itemIds: readonly string[]): void {
  if (typeof window === "undefined" || itemIds.length === 0) return;
  const closed = new Set(itemIds);
  const now = Date.now();
  const kept = read(now).filter((entry) => !closed.has(entry.itemId));
  if (kept.length !== read(now).length) write(kept);
}
