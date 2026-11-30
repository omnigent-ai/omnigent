// Unsaved file buffers retained across editor unmounts in this app run.
export interface FileEditorDraft {
  content: string;
  baseline: string;
  external: string | null;
  claimed: boolean;
}

const drafts = new Map<string, FileEditorDraft>();
const warnBeforeUnload = (event: BeforeUnloadEvent) => event.preventDefault();

function draftKey(conversationId: string, path: string): string {
  return JSON.stringify([conversationId, path]);
}

export function rememberFileDraft(
  conversationId: string,
  path: string,
  draft: Omit<FileEditorDraft, "claimed">,
): FileEditorDraft {
  const entry = { ...draft, claimed: false };
  if (drafts.size === 0 && typeof window !== "undefined") {
    window.addEventListener("beforeunload", warnBeforeUnload);
  }
  drafts.set(draftKey(conversationId, path), entry);
  return entry;
}

export function claimFileDraft(conversationId: string, path: string): FileEditorDraft | undefined {
  const draft = drafts.get(draftKey(conversationId, path));
  if (!draft || draft.claimed) return undefined;
  // A detached save must not write or clear a draft reclaimed by another editor.
  draft.claimed = true;
  return draft;
}

export function isCurrentFileDraft(
  conversationId: string,
  path: string,
  draft: FileEditorDraft,
): boolean {
  return drafts.get(draftKey(conversationId, path)) === draft;
}

export function clearFileDraft(
  conversationId: string,
  path: string,
  draft?: FileEditorDraft,
): void {
  const key = draftKey(conversationId, path);
  if (!draft || drafts.get(key) === draft) drafts.delete(key);
  if (drafts.size === 0 && typeof window !== "undefined") {
    window.removeEventListener("beforeunload", warnBeforeUnload);
  }
}
