import { useSyncExternalStore } from "react";
import { mergeTaggedDrafts, readTaggedMentions, type TaggedMentions } from "./composerMentions";
import { readComposerDraft, type ComposerDraft } from "./replyDraft";
import type { Comment } from "@/hooks/useComments";
import { isLocalReviewComment } from "./localReviewComments";
import {
  loadAttachments,
  pruneSavedAttachments,
  saveAttachments,
  trackAttachments,
} from "./storedAttachments";

export interface SessionDraft extends ComposerDraft {
  files: File[];
  /** Files and sessions tagged with "@", so restored tokens still expand on send. */
  mentions?: TaggedMentions;
  reviewComments?: Comment[];
}

type StoredDraft =
  | string
  | (ComposerDraft & { mentions?: TaggedMentions; reviewComments?: Comment[]; fileIds?: string[] });

const SESSION_DRAFTS_KEY = "omnigent.sessionDrafts";
const listeners = new Set<() => void>();
const retiredDraftIds = new Set<string>();
// How many times this tab has written each id's draft, emptied ones included.
const draftRevisions = new Map<string, number>();
// Saved attachments (see `storedAttachments`) a draft names but doesn't hold yet: still loading, or
// unreadable. The draft keeps them, and its record names them, until they load or it is sent or
// discarded; editing its text, even to nothing, doesn't let them go.
const unloadedFileIds = new Map<string, string[]>();
// Saved attachments of a message sent while this page couldn't read them. The record names them,
// so a later page brings them back to the draft; this page doesn't, so its next message won't take
// them.
const laterPageFileIds = new Map<string, string[]>();
// The saved attachments each stored draft names, as last written.
const namedFileIds = new Map<string, string[]>();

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
      const rawFileIds =
        typeof entry === "object" && entry !== null
          ? (entry as { fileIds?: unknown }).fileIds
          : undefined;
      const fileIds = Array.isArray(rawFileIds)
        ? rawFileIds.filter((fileId): fileId is string => typeof fileId === "string")
        : [];
      if (!draft || !(draft.text || reviewComments.length || fileIds.length)) continue;
      drafts.set(id, {
        ...draft,
        files: [],
        ...(mentions ? { mentions } : {}),
        ...(reviewComments.length ? { reviewComments } : {}),
      });
      if (fileIds.length) unloadedFileIds.set(id, fileIds);
    }
    return drafts;
  } catch {
    return new Map();
  }
}

function saveDraftsToStorage(): void {
  if (typeof window === "undefined") return;
  try {
    const entries: Record<string, StoredDraft> = {};
    namedFileIds.clear();
    for (const id of new Set([...sessionDrafts.keys(), ...laterPageFileIds.keys()])) {
      const draft = sessionDrafts.get(id) ?? { text: "", files: [] };
      const fileIds = [
        ...(laterPageFileIds.get(id) ?? []),
        ...(unloadedFileIds.get(id) ?? []),
        ...saveAttachments(draft.files),
      ];
      if (!draft.text && !draft.reviewComments?.length && !fileIds.length) continue;
      if (fileIds.length) namedFileIds.set(id, fileIds);
      const tagged =
        draft.mentions && (draft.mentions.files.length > 0 || draft.mentions.sessions.length > 0)
          ? draft.mentions
          : undefined;
      entries[id] =
        draft.replyDraft || tagged || draft.reviewComments?.length || fileIds.length
          ? {
              text: draft.text,
              ...(fileIds.length ? { fileIds } : {}),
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

/** Give the drafts the attachments they name but don't hold yet, saved by an earlier page. */
async function loadDraftFiles(): Promise<void> {
  const loading = [...unloadedFileIds];
  if (loading.length === 0) return;
  const found = await loadAttachments(loading.flatMap(([, fileIds]) => fileIds));
  // Unreadable: the drafts keep naming the files, for a later page to load.
  if (found === null) return;
  const requested = new Set(loading.map(([, fileIds]) => fileIds));
  // Only drafts still naming these files: one sent, discarded or retired meanwhile had them, not
  // the draft typed next. A draft that got its session's real id has them under that id.
  for (const [id, fileIds] of [...unloadedFileIds]) {
    if (!requested.has(fileIds)) continue;
    unloadedFileIds.delete(id);
    const draft = sessionDrafts.get(id);
    const files = fileIds.flatMap((fileId) => found.get(fileId) ?? []);
    if (draft && files.length)
      sessionDrafts.set(id, { ...draft, files: [...draft.files, ...files] });
  }
  saveDraftsToStorage();
  notifyListeners();
}

let draftFilesLoaded = loadDraftFiles();
pruneSavedAttachments();
trackAttachments(() =>
  [...unloadedFileIds.values(), ...laterPageFileIds.values(), ...namedFileIds.values()].flat(),
);

/**
 * Load the attachments the drafts name but don't hold yet, as a page does when it loads. For
 * tests that set a page's drafts up in place.
 */
export function loadSessionDraftFiles(): Promise<void> {
  draftFilesLoaded = loadDraftFiles();
  return draftFilesLoaded;
}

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
    if (unloadedFileIds.has(conversationId))
      sessionDrafts.set(conversationId, { text: "", files: [] });
    else sessionDrafts.delete(conversationId);
  } else {
    sessionDrafts.set(conversationId, { ...draft, ...(reviewComments ? { reviewComments } : {}) });
  }
  saveDraftsToStorage();
  notifyListeners();
}

/**
 * Have `conversationId`'s draft name saved attachments this page couldn't read, so a later page
 * brings them into the composer, as for a draft whose own files couldn't be read.
 */
export function keepUnloadedDraftFiles(conversationId: string, fileIds: readonly string[]): void {
  if (fileIds.length === 0 || retiredDraftIds.has(conversationId)) return;
  const named = unloadedFileIds.get(conversationId) ?? [];
  unloadedFileIds.set(conversationId, [...named, ...fileIds.filter((id) => !named.includes(id))]);
  if (!sessionDrafts.has(conversationId))
    sessionDrafts.set(conversationId, { text: "", files: [] });
  saveDraftsToStorage();
  notifyListeners();
}

/** Whether `conversationId`'s draft names saved attachments it doesn't hold yet. */
export function hasUnloadedDraftFiles(conversationId: string): boolean {
  return unloadedFileIds.has(conversationId);
}

/**
 * Leave the attachments `conversationId`'s draft couldn't load for a later page, apart from the
 * draft: its message goes without them, and the next one typed here mustn't take them.
 */
export function deferUnloadedDraftFiles(conversationId: string): void {
  const fileIds = unloadedFileIds.get(conversationId);
  if (!fileIds) return;
  unloadedFileIds.delete(conversationId);
  const later = laterPageFileIds.get(conversationId) ?? [];
  laterPageFileIds.set(conversationId, [...later, ...fileIds.filter((id) => !later.includes(id))]);
  const draft = sessionDrafts.get(conversationId);
  if (draft && !draft.text && !draft.files.length && !draft.reviewComments?.length)
    sessionDrafts.delete(conversationId);
  saveDraftsToStorage();
  notifyListeners();
}

/**
 * Let go of the attachments `conversationId`'s draft hasn't loaded yet, because the draft was
 * sent or discarded: they belong to no message the composer holds now.
 */
export function discardUnloadedDraftFiles(conversationId: string): void {
  if (!unloadedFileIds.delete(conversationId)) return;
  const draft = sessionDrafts.get(conversationId);
  if (draft && !draft.text && !draft.files.length && !draft.reviewComments?.length)
    sessionDrafts.delete(conversationId);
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
  unloadedFileIds.delete(conversationId);
  if (draft === undefined) return undefined;
  sessionDrafts.delete(conversationId);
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
  // Files still loading for the draft move with it.
  const unloaded = unloadedFileIds.get(temporaryConversationId);
  const draft = retireSessionDraft(temporaryConversationId);
  if (draft === undefined) return undefined;
  if (unloaded) unloadedFileIds.set(conversationId, unloaded);
  else unloadedFileIds.delete(conversationId);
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
    (draft.text.trim() !== "" ||
      draft.files.length > 0 ||
      !!draft.reviewComments?.length ||
      unloadedFileIds.has(conversationId))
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
  retiredDraftIds.clear();
  unloadedFileIds.clear();
  laterPageFileIds.clear();
  draftRevisions.clear();
  saveDraftsToStorage();
  notifyListeners();
}
