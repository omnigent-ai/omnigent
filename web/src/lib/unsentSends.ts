// Sends this tab hasn't seen answered, and queued messages, per session in sessionStorage, with
// their attachments in IndexedDB. The server can hold a POST for minutes (a sandbox launch or
// wake) without persisting it, and the queue lives in memory, so a reload would otherwise lose them.
import { isPageHiding } from "./pageLifecycle";
import { readComposerDraft, type StoredReplyDraft } from "./replyDraft";
import {
  attachmentsKey,
  forgetAttachments,
  loadAttachments,
  saveAttachments,
} from "./storedAttachments";

export interface UnsentSend {
  stableId: string;
  text: string;
  replyDraft?: StoredReplyDraft;
  /** The sender (`getCurrentUserId`), so another account in this tab can't recover it. */
  authorId: string;
  /** Where its attachments were saved, if it has any (see `loadSendAttachments`). */
  filesKey?: string;
}

/** A message to record, with the attachments it carries. */
export type SendWithFiles = UnsentSend & { files?: readonly File[] };

const UNSENT_SENDS_KEY = "omnigent.unsentSends";
const QUEUED_SENDS_KEY = "omnigent.queuedSends";

function parseSend(entry: unknown): UnsentSend | null {
  const draft = readComposerDraft(entry);
  if (!draft?.text || typeof entry !== "object" || entry === null) return null;
  const { stableId, authorId, filesKey } = entry as {
    stableId?: unknown;
    authorId?: unknown;
    filesKey?: unknown;
  };
  // A record with no sender can't be matched to the viewer.
  if (typeof stableId !== "string" || typeof authorId !== "string") return null;
  return { ...draft, stableId, authorId, ...(typeof filesKey === "string" ? { filesKey } : {}) };
}

/**
 * A session's unsent-send records. Each session holds a list, one record per message. A record
 * written before the list existed is a single object, read as a one-message list.
 */
function parseUnsentList(entry: unknown): UnsentSend[] | null {
  const sends = (Array.isArray(entry) ? entry : [entry])
    .map(parseSend)
    .filter((send): send is UnsentSend => send !== null);
  return sends.length > 0 ? sends : null;
}

function parseQueue(entry: unknown): UnsentSend[] | null {
  const sends = Array.isArray(entry) ? entry.map(parseSend).filter((send) => send !== null) : [];
  return sends.length > 0 ? sends : null;
}

function read<T>(key: string, parse: (entry: unknown) => T | null): Record<string, T> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.sessionStorage.getItem(key);
    const entries: unknown = raw ? JSON.parse(raw) : {};
    if (typeof entries !== "object" || entries === null || Array.isArray(entries)) return {};
    const records: Record<string, T> = {};
    for (const [conversationId, entry] of Object.entries(entries)) {
      const record = parse(entry);
      if (record !== null) records[conversationId] = record;
    }
    return records;
  } catch {
    return {};
  }
}

function write(records: Record<string, unknown>, key: string): void {
  if (typeof window === "undefined") return;
  try {
    if (Object.keys(records).length === 0) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, JSON.stringify(records));
  } catch {
    // Storage full or unavailable: a reload mid-send loses the text, as before.
  }
}

function withFiles({ files = [], ...send }: SendWithFiles): UnsentSend {
  if (files.length === 0) return send;
  const filesKey = attachmentsKey(`send:${send.stableId}`);
  saveAttachments(filesKey, files);
  return { ...send, filesKey };
}

/** Delete the attachments of `dropped` records that no record holds any longer. */
function forgetDroppedFiles(dropped: readonly UnsentSend[]): void {
  if (!dropped.some((send) => send.filesKey)) return;
  const held = new Set(
    [
      ...Object.values(read(UNSENT_SENDS_KEY, parseUnsentList)),
      ...Object.values(read(QUEUED_SENDS_KEY, parseQueue)),
    ].flatMap((sends) => sends.flatMap((send) => send.filesKey ?? [])),
  );
  for (const { filesKey } of dropped) {
    if (filesKey && !held.has(filesKey)) forgetAttachments(filesKey);
  }
}

/** Record a message about to be POSTed. Each message keeps its own record, keyed by its id. */
export function rememberUnsentSend(conversationId: string, send: SendWithFiles): void {
  const records = read(UNSENT_SENDS_KEY, parseUnsentList);
  const [replaced, others] = partition(records[conversationId] ?? [], send.stableId);
  write({ ...records, [conversationId]: [...others, withFiles(send)] }, UNSENT_SENDS_KEY);
  forgetDroppedFiles(replaced);
}

/** Drop one message's record once this tab has seen that send settle. Other records stay. */
export function forgetUnsentSend(conversationId: string, stableId: string): void {
  // A page going away aborts its open sends; their records stay for the next page.
  if (isPageHiding()) return;
  const records = read(UNSENT_SENDS_KEY, parseUnsentList);
  const [dropped, left] = partition(records[conversationId] ?? [], stableId);
  if (dropped.length === 0) return;
  const next = Object.fromEntries(Object.entries(records).filter(([id]) => id !== conversationId));
  if (left.length > 0) next[conversationId] = left;
  write(next, UNSENT_SENDS_KEY);
  forgetDroppedFiles(dropped);
}

/** `sends` split into the records of message `stableId` and the rest. */
function partition(sends: readonly UnsentSend[], stableId: string): [UnsentSend[], UnsentSend[]] {
  return [
    sends.filter((send) => send.stableId === stableId),
    sends.filter((send) => send.stableId !== stableId),
  ];
}

/** Every unsent message a session's records hold, in the order they were sent. */
export function peekUnsentSends(conversationId: string): UnsentSend[] {
  return read(UNSENT_SENDS_KEY, parseUnsentList)[conversationId] ?? [];
}

/** The latest unsent message a session holds, if any. */
export function peekUnsentSend(conversationId: string): UnsentSend | null {
  const sends = peekUnsentSends(conversationId);
  return sends[sends.length - 1] ?? null;
}

/** Record the messages a session's queue holds, in order; an empty list clears it. */
export function rememberQueuedSends(conversationId: string, sends: readonly SendWithFiles[]): void {
  if (isPageHiding()) return;
  const queues = Object.entries(read(QUEUED_SENDS_KEY, parseQueue));
  const others = queues.filter(([id]) => id !== conversationId);
  const kept = sends.map(withFiles);
  write(
    Object.fromEntries(kept.length > 0 ? [...others, [conversationId, kept]] : others),
    QUEUED_SENDS_KEY,
  );
  forgetDroppedFiles(queues.find(([id]) => id === conversationId)?.[1] ?? []);
}

/** The messages kept for a session's queue, in order. */
export function peekQueuedSends(conversationId: string): UnsentSend[] {
  return read(QUEUED_SENDS_KEY, parseQueue)[conversationId] ?? [];
}

/** The saved attachments of `sends` by stable id, leaving out those with none. */
export async function loadSendAttachments(
  sends: readonly UnsentSend[],
): Promise<Map<string, File[]>> {
  const saved = await loadAttachments(sends.flatMap((send) => send.filesKey ?? []));
  return new Map(
    sends.flatMap(({ stableId, filesKey }) => {
      const files = filesKey === undefined ? undefined : saved.get(filesKey);
      return files ? [[stableId, files] as const] : [];
    }),
  );
}

/** Clear every record, for isolated tests. */
export function clearUnsentSends(): void {
  write({}, UNSENT_SENDS_KEY);
  write({}, QUEUED_SENDS_KEY);
}
