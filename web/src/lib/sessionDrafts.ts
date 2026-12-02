import { useSyncExternalStore } from "react";
import { mergeTaggedDrafts, readTaggedMentions, type TaggedMentions } from "./composerMentions";
import { readComposerDraft, type ComposerDraft } from "./replyDraft";
import type { Comment } from "@/hooks/useComments";
import { isLocalReviewComment } from "./localReviewComments";
import { randomUUID } from "./randomUUID";
import {
  attachmentsKey,
  forgetAttachments,
  saveAttachments,
  takeAttachments,
} from "./storedAttachments";

export interface SessionDraft extends ComposerDraft {
  files: File[];
  /** Files and sessions tagged with "@", so restored tokens still expand on send. */
  mentions?: TaggedMentions;
  reviewComments?: Comment[];
}

type StoredDraft =
  | string
  | (ComposerDraft & { mentions?: TaggedMentions; reviewComments?: Comment[]; filesKey?: string });

const SESSION_DRAFTS_KEY = "omnigent.sessionDrafts";
const listeners = new Set<() => void>();
const retiredDraftIds = new Set<string>();
// How many times this tab has written each id's draft, emptied ones included.
const draftRevisions = new Map<string, number>();

// The key of each draft's attachments in IndexedDB (see `storedAttachments`).
const draftFileKeys = new Map<string, string>();
// Drafts whose attachments an earlier page saved, which this page is still loading.
const loadingDraftFiles = new Map<string, string>();

function noteDraftWrite(conversationId: string): void {
  draftRevisions.set(conversationId, (draftRevisions.get(conversationId) ?? 0) + 1);
}

function loadDraftsFromStorage(): Map<string, SessionDraft> {
  if (typeof window === "undefined") return new Map();
  try {
    const raw = window.sessionStorage.getItem(SESSION_DRAFTS_KEY);
    if (!raw) return new Map();
    const entries: unknown = JSON.parse(raw);
    if (typeof entries !== "object" || entries === null || Array.isArray(entries)) return new Map();
    const drafts = new Map<string, SessionDraft>();
    for (const [id, entry] of Object.entries(entries)) {
      const draft = readComposerDraft(entry);
      const mentions =
        typeof entry === "object" && entry !== null
          ? readTaggedMentions((entry as { mentions?: unknown }).mentions)
          : undefined;
      const rawComments =
        entry && typeof entry === "object" && "reviewComments" in entry
          ? entry.reviewComments
          : undefined;
      const reviewComments = Array.isArray(rawComments)
        ? rawComments.filter(
            (comment) => isLocalReviewComment(comment) && comment.conversation_id === id,
          )
        : [];
      if (!draft || !(draft.text || reviewComments.length)) continue;
      drafts.set(id, {
        ...draft,
        files: [],
        ...(mentions ? { mentions } : {}),
        ...(reviewComments.length ? { reviewComments } : {}),
      });
      const filesKey =
        typeof entry === "object" && entry !== null
          ? (entry as { filesKey?: unknown }).filesKey
          : undefined;
      if (typeof filesKey === "string") {
        draftFileKeys.set(id, filesKey);
        loadingDraftFiles.set(id, filesKey);
      }
    }
    return drafts;
  } catch {
    return new Map();
  }
}

const keepsFiles = (draft: SessionDraft | undefined): draft is SessionDraft =>
  !!draft?.files.length && (!!draft.text || !!draft.reviewComments?.length);

/** Save the attachments of the drafts a reload brings back, and delete the rest. */
function saveDraftFiles(): void {
  for (const [id, draft] of sessionDrafts) {
    // Saved files stay as they are until they've joined their draft.
    if (!keepsFiles(draft) || loadingDraftFiles.has(id)) continue;
    let key = draftFileKeys.get(id);
    if (key === undefined) {
      key = attachmentsKey(`draft:${randomUUID()}`);
      draftFileKeys.set(id, key);
    }
    saveAttachments(key, draft.files);
  }
  for (const [id, key] of draftFileKeys) {
    if (loadingDraftFiles.has(id) || keepsFiles(sessionDrafts.get(id))) continue;
    draftFileKeys.delete(id);
    forgetAttachments(key);
  }
}

function saveDraftsToStorage(): void {
  if (typeof window === "undefined") return;
  saveDraftFiles();
  try {
    const entries: Record<string, StoredDraft> = {};
    for (const [id, draft] of sessionDrafts) {
      if (!draft.text && !draft.reviewComments?.length) continue;
      const tagged =
        draft.mentions && (draft.mentions.files.length > 0 || draft.mentions.sessions.length > 0)
          ? draft.mentions
          : undefined;
      const filesKey = draftFileKeys.get(id);
      entries[id] =
        draft.replyDraft || tagged || draft.reviewComments?.length || filesKey
          ? {
              text: draft.text,
              ...(filesKey ? { filesKey } : {}),
              ...(draft.reviewComments?.length ? { reviewComments: draft.reviewComments } : {}),
              ...(draft.replyDraft ? { replyDraft: draft.replyDraft } : {}),
              ...(tagged ? { mentions: tagged } : {}),
            }
          : draft.text;
    }
    if (Object.keys(entries).length === 0) {
      window.sessionStorage.removeItem(SESSION_DRAFTS_KEY);
    } else {
      window.sessionStorage.setItem(SESSION_DRAFTS_KEY, JSON.stringify(entries));
    }
  } catch {
    // Storage full or unavailable — drafts still work in-memory.
  }
}

const sessionDrafts = loadDraftsFromStorage();

/** Give the drafts read from storage the attachments saved with them, under this page's keys. */
async function loadDraftFiles(): Promise<void> {
  if (loadingDraftFiles.size === 0) return;
  const taken = await takeAttachments([...loadingDraftFiles.values()]);
  // Not taken: the drafts keep pointing at the saved files, for the next page to try.
  if (taken === null) return;
  for (const [id, savedKey] of loadingDraftFiles) {
    const draft = sessionDrafts.get(id);
    const found = taken.get(savedKey);
    taken.delete(savedKey);
    draftFileKeys.delete(id);
    if (draft && found) {
      sessionDrafts.set(id, { ...draft, files: [...draft.files, ...found.files] });
      draftFileKeys.set(id, found.key);
    }
  }
  loadingDraftFiles.clear();
  // Delete the copies taken for drafts cleared, sent or retired while they loaded.
  for (const { key } of taken.values()) forgetAttachments(key);
  saveDraftsToStorage();
  notifyListeners();
}

const draftFilesLoaded = loadDraftFiles();

/** Resolves once the drafts read from storage have the attachments saved with them. */
export function sessionDraftFilesLoaded(): Promise<void> {
  return draftFilesLoaded;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Call `listener` after any session draft is written, so it can compare the draft it holds. */
export function subscribeSessionDrafts(listener: () => void): () => void {
  return subscribe(listener);
}

function notifyListeners(): void {
  for (const listener of listeners) listener();
}

export function getSessionDraft(conversationId: string): SessionDraft | undefined {
  return sessionDrafts.get(conversationId);
}

export function setSessionDraft(conversationId: string, draft: SessionDraft): void {
  if (retiredDraftIds.has(conversationId)) return;
  noteDraftWrite(conversationId);
  const reviewComments = draft.reviewComments ?? sessionDrafts.get(conversationId)?.reviewComments;
  if (draft.text === "" && draft.files.length === 0 && !reviewComments?.length) {
    sessionDrafts.delete(conversationId);
    // Attachments still loading belong to the draft just cleared, not to one typed next.
    loadingDraftFiles.delete(conversationId);
  } else {
    sessionDrafts.set(conversationId, { ...draft, ...(reviewComments ? { reviewComments } : {}) });
  }
  saveDraftsToStorage();
  notifyListeners();
}

/** Replace a session draft's tags, keeping its text, attachments and review comments. */
export function setSessionMentions(
  conversationId: string,
  mentions: TaggedMentions | undefined,
): void {
  const tagged = mentions && (mentions.files.length > 0 || mentions.sessions.length > 0);
  const draft = sessionDrafts.get(conversationId) ?? { text: "", files: [] };
  setSessionDraft(conversationId, { ...draft, mentions: tagged ? mentions : undefined });
}

/** Remove a draft and ignore any late cleanup write for the retired id. */
export function retireSessionDraft(conversationId: string): SessionDraft | undefined {
  const draft = sessionDrafts.get(conversationId);
  retiredDraftIds.add(conversationId);
  if (draft === undefined) return undefined;
  sessionDrafts.delete(conversationId);
  loadingDraftFiles.delete(conversationId);
  saveDraftsToStorage();
  notifyListeners();
  return draft;
}

/** Merge a failed temporary session's unsent input back into its source draft. */
export function recoverFailedSessionDraft<
  T extends { message: string; files: File[]; mentions?: TaggedMentions },
>(originalDraft: T, temporaryConversationId?: string): T {
  if (temporaryConversationId === undefined) return originalDraft;
  const temporaryDraft = retireSessionDraft(temporaryConversationId);
  if (temporaryDraft === undefined) return originalDraft;
  // The two composers allocate tokens independently; reconcile them so a shared
  // token can't make one draft's tag expand to the other's target.
  const merged = mergeTaggedDrafts(originalDraft.mentions, temporaryDraft);
  const message = [originalDraft.message, merged.text]
    .filter((part) => part.trim() !== "")
    .join("\n\n");
  return {
    ...originalDraft,
    message,
    files: [...originalDraft.files, ...temporaryDraft.files],
    ...(merged.mentions ? { mentions: merged.mentions } : {}),
  };
}

/** Move an unsent draft when a temporary conversation receives its real id. */
export function promoteSessionDraft(
  temporaryConversationId: string,
  conversationId: string,
): SessionDraft | undefined {
  const draft = sessionDrafts.get(temporaryConversationId);
  retiredDraftIds.add(temporaryConversationId);
  if (draft === undefined) return undefined;
  sessionDrafts.delete(temporaryConversationId);
  const replaced = draftFileKeys.get(conversationId);
  if (replaced !== undefined) forgetAttachments(replaced);
  // Its saved attachments, loaded or still loading, move with it.
  for (const keys of [draftFileKeys, loadingDraftFiles]) {
    const key = keys.get(temporaryConversationId);
    keys.delete(temporaryConversationId);
    if (key === undefined) keys.delete(conversationId);
    else keys.set(conversationId, key);
  }
  noteDraftWrite(conversationId);
  sessionDrafts.set(conversationId, draft);
  saveDraftsToStorage();
  notifyListeners();
  return draft;
}

/**
 * Whether this tab has written *conversationId*'s draft, even one the user
 * then emptied, as opposed to never having touched it.
 */
export function sessionDraftWasWritten(conversationId: string): boolean {
  return draftRevisions.has(conversationId);
}

/**
 * How many times this tab has written *conversationId*'s draft; an unchanged
 * count means nothing has written it since.
 */
export function sessionDraftRevision(conversationId: string): number {
  return draftRevisions.get(conversationId) ?? 0;
}

export function hasSessionDraft(conversationId: string): boolean {
  const draft = sessionDrafts.get(conversationId);
  return (
    draft !== undefined &&
    (draft.text.trim() !== "" || draft.files.length > 0 || !!draft.reviewComments?.length)
  );
}

const NO_REVIEW_COMMENTS: Comment[] = [];

export function useSessionReviewComments(conversationId: string | null): Comment[] {
  return useSyncExternalStore(
    subscribe,
    () =>
      (conversationId ? sessionDrafts.get(conversationId)?.reviewComments : undefined) ??
      NO_REVIEW_COMMENTS,
    () => NO_REVIEW_COMMENTS,
  );
}

/** The session draft's tags, re-rendering the caller when they change. */
export function useSessionMentions(conversationId: string | null): TaggedMentions | undefined {
  return useSyncExternalStore(
    subscribe,
    () => (conversationId ? sessionDrafts.get(conversationId)?.mentions : undefined),
    () => undefined,
  );
}

export function useHasSessionDraft(conversationId: string): boolean {
  return useSyncExternalStore(
    subscribe,
    () => hasSessionDraft(conversationId),
    () => false,
  );
}

const ignoreDrafts = () => () => {};

function draftIdsKey(): string {
  return [...sessionDrafts.keys()].filter(hasSessionDraft).sort().join("\n");
}

/**
 * The ids holding a draft, as one string that changes only when a draft appears
 * or clears — so typing doesn't re-render a subscriber. Disabled: "" and no
 * subscription.
 */
export function useSessionDraftIds(enabled = true): string {
  return useSyncExternalStore(
    enabled ? subscribe : ignoreDrafts,
    enabled ? draftIdsKey : () => "",
    () => "",
  );
}

/** Clear all drafts, primarily for logout/reset flows and isolated tests. */
export function clearSessionDrafts(): void {
  sessionDrafts.clear();
  loadingDraftFiles.clear();
  retiredDraftIds.clear();
  draftRevisions.clear();
  saveDraftsToStorage();
  notifyListeners();
}
