// Shared auto-save orchestration for the file-viewer editors (TipTap markdown +
// Monaco code). Owns everything that was identical between the two: the write
// mutation, the single-flight save with a pre-write conflict check, the
// save-after-teardown guard, and the debounce/flush wiring (on edit, on unmount,
// on reconnect). Each editor keeps its own *content access* — getContent
// / isEditorDirty / baselineRef — because that's intrinsically tied to the
// editor instance (TipTap's getMarkdown() vs Monaco's tracked buffer).

import { useCallback, useEffect, useRef } from "react";
import type { RefObject } from "react";
import { useWriteFileContent } from "@/hooks/useWriteFileContent";
import { fetchFileContent } from "@/hooks/useFileContent";
import { useWorkspaceServeable } from "@/hooks/useWorkspaceChangedFiles";
import { useAutoSave } from "./useAutoSave";
import type { FinishServerCheck } from "./useMarkdownEditorSync";
import {
  claimFileDraft,
  clearFileDraft,
  isCurrentFileDraft,
  rememberFileDraft,
  type FileEditorDraft,
} from "./fileEditorDrafts";

// Debounce between the last edit and an auto-save — long enough to coalesce a
// burst of typing, short enough to keep the dirty window brief. Shared so both
// editor surfaces behave identically.
const AUTOSAVE_DELAY_MS = 1000;

// A stalled pre-write conflict check gives up after this long, and the save
// proceeds as if the check had failed.
export const CONFLICT_CHECK_TIMEOUT_MS = 10_000;

interface UseEditorAutoSaveOptions {
  conversationId: string;
  path: string;
  /** Editing permitted (edit permission and not truncated). Gates auto-save. */
  canEdit: boolean;
  // ── From useMarkdownEditorSync (the shared sync / dirty / conflict hook) ──
  /** React dirty flag; drives the flush-on-reconnect effect. */
  isDirty: boolean;
  setDirty: (dirty: boolean) => void;
  /** True while an unresolved external-edit conflict suppresses auto-save. */
  hasExternalUpdate: boolean;
  markSaved: (content: string) => void;
  beginServerCheck: () => FinishServerCheck;
  getServerState: () => { baseline: string; external: string | null };
  dismissExternalUpdate: () => void;
  discardAndApplyExternal: () => void;
  discardRef?: RefObject<(() => void) | null>;
  // ── Editor-specific content access ──
  /**
   * Last-saved baseline. Compared against on save (to skip a no-op write) and
   * advanced to the saved content on success. The editor also writes it from
   * its own mount / external-update paths; null means "not yet baselined".
   */
  baselineRef: RefObject<string | null>;
  /** Live buffer content, read lazily at save time. */
  getContent: () => string;
  /** Live dirty check (buffer vs baseline) without re-reading React state. */
  isEditorDirty: () => boolean;
}

interface UseEditorAutoSaveResult {
  /** Stable schedule / flush / cancel — safe as an effect dependency. */
  autoSave: ReturnType<typeof useAutoSave>;
  /** True when the workspace is unreachable — surfaced in the editor's status UI. */
  saveDisabled: boolean;
  /** The write mutation, for save-status UI (isPending / isError / isSuccess). */
  writeFile: ReturnType<typeof useWriteFileContent>;
  claimDraft: (serverContent: string) => FileEditorDraft | undefined;
  discardChanges: () => void;
}

/**
 * Wire an editor's live content to debounced, single-flight auto-save with
 * external-edit conflict detection and a teardown guard.
 *
 * @param options See {@link UseEditorAutoSaveOptions}.
 * @returns The auto-save controls plus the offline flag and write mutation for
 *   the caller's status UI.
 */
export function useEditorAutoSave({
  conversationId,
  path,
  canEdit,
  isDirty,
  setDirty,
  hasExternalUpdate,
  markSaved,
  beginServerCheck,
  getServerState,
  dismissExternalUpdate,
  discardAndApplyExternal,
  discardRef,
  baselineRef,
  getContent,
  isEditorDirty,
}: UseEditorAutoSaveOptions): UseEditorAutoSaveResult {
  const owner = useRef({ conversationId, path }).current;
  const ownerIsCurrent = owner.conversationId === conversationId && owner.path === path;
  const ownerIsCurrentRef = useRef(ownerIsCurrent);
  ownerIsCurrentRef.current = ownerIsCurrent;
  const writeFile = useWriteFileContent(owner.conversationId);
  const writeFileRef = useRef(writeFile);
  writeFileRef.current = writeFile;
  // A reachable host lets the save endpoint reconnect a sleeping runner.
  // Only buffer edits when neither the runner nor its host is reachable.
  const saveDisabled = useWorkspaceServeable(owner.conversationId) === false;
  const draftRef = useRef<FileEditorDraft | null>(null);
  const discardedRef = useRef(false);
  const discardVersionRef = useRef(0);
  const claimDraft = useCallback(
    (serverContent: string) => {
      if (!ownerIsCurrentRef.current) return undefined;
      const draft = claimFileDraft(owner.conversationId, owner.path);
      if (!draft) return undefined;
      if (draft.content === serverContent && draft.external === null) {
        clearFileDraft(owner.conversationId, owner.path, draft);
        return undefined;
      }
      draftRef.current = draft;
      return draft;
    },
    [owner],
  );

  // A detached save must not mutate sync state now owned by another file.
  // Reset on setup so StrictMode's effect replay still treats it as mounted.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // handleSave restarts itself when its conflict check went stale.
  const handleSaveRef = useRef<(value: string) => Promise<void>>(async () => {});
  const handleSave = useCallback(
    async (value: string) => {
      if (discardedRef.current || (mountedRef.current && !ownerIsCurrentRef.current)) return;
      const discardVersion = discardVersionRef.current;
      if (value === baselineRef.current) {
        if (mountedRef.current) setDirty(false);
        else if (draftRef.current)
          clearFileDraft(owner.conversationId, owner.path, draftRef.current);
        return;
      }
      writeFileRef.current.reset();
      try {
        // GET the live file first: if another writer changed it since the last
        // refresh, raise the conflict instead of clobbering their edit. A write
        // landing between this GET and the PUT can still be lost (last writer wins).
        const finishCheck = beginServerCheck();
        const checkTimeout = new AbortController();
        const timer = window.setTimeout(() => checkTimeout.abort(), CONFLICT_CHECK_TIMEOUT_MS);
        let serverContent: string | null = null;
        try {
          const fresh = await fetchFileContent(
            owner.conversationId,
            owner.path,
            checkTimeout.signal,
          );
          if (fresh.encoding === "utf-8") serverContent = fresh.content;
        } catch {
          // Best-effort: a failed or timed-out conflict-check GET must not block saving.
        } finally {
          window.clearTimeout(timer);
        }
        if (
          discardVersion !== discardVersionRef.current ||
          (mountedRef.current && !ownerIsCurrentRef.current)
        )
          return;
        let saveContent = value;
        if (mountedRef.current) {
          const outcome = finishCheck(serverContent);
          if (outcome === "conflict") return;
          // A refresh landed during the GET, so its response and `value` may be
          // older than what's shown: start over from the current buffer.
          if (outcome === "stale") return handleSaveRef.current(getContent());
          // Clean again after the GET (undone, or a refresh applied newer server
          // content): writing the captured value would overwrite what's shown.
          if (!isEditorDirty()) {
            setDirty(false);
            return;
          }
        } else {
          const draft = draftRef.current;
          if (
            !draft ||
            draft.claimed ||
            !isCurrentFileDraft(owner.conversationId, owner.path, draft) ||
            draft.external !== null ||
            serverContent === null
          )
            return;
          if (serverContent === draft.content) {
            clearFileDraft(owner.conversationId, owner.path, draft);
            return;
          }
          if (serverContent !== draft.baseline) {
            draft.external = serverContent;
            return;
          }
          saveContent = draft.content;
        }
        await writeFileRef.current.mutateAsync({ path: owner.path, content: saveContent });
        if (!mountedRef.current || !ownerIsCurrentRef.current) {
          const draft = draftRef.current;
          if (
            draft &&
            !draft.claimed &&
            isCurrentFileDraft(owner.conversationId, owner.path, draft)
          ) {
            if (draft.content === saveContent)
              clearFileDraft(owner.conversationId, owner.path, draft);
            else draft.baseline = saveContent;
          }
          return;
        }
        baselineRef.current = saveContent;
        // Mark so the server echo is recognised as our own write, not an
        // external edit (which would falsely raise hasExternalUpdate).
        markSaved(saveContent);
        // Edits typed during the write stay unsaved, so an external update must
        // raise a conflict rather than replace them. isEditorDirty compares the
        // buffer or document snapshot just saved, never re-serialised Markdown.
        const stillDirty = isEditorDirty();
        setDirty(stillDirty);
        if (!stillDirty && draftRef.current) {
          clearFileDraft(owner.conversationId, owner.path, draftRef.current);
          draftRef.current = null;
        }
        // The user's save wins; drop any stashed external content so the
        // "became clean" sync effect doesn't overwrite the editor with it.
        dismissExternalUpdate();
      } catch {
        // Surfaced via writeFile.isError in the editor's status UI.
      }
    },
    [
      owner,
      setDirty,
      dismissExternalUpdate,
      markSaved,
      beginServerCheck,
      baselineRef,
      getContent,
      isEditorDirty,
    ],
  );
  handleSaveRef.current = handleSave;

  // Auto-save is suppressed when read-only, the workspace is unreachable, or an
  // external-edit conflict is unresolved (user must pick Keep mine / Load latest
  // first).
  const autoSaveEnabled = ownerIsCurrent && canEdit && !saveDisabled && !hasExternalUpdate;

  const autoSave = useAutoSave({
    delayMs: AUTOSAVE_DELAY_MS,
    enabled: autoSaveEnabled,
    getContent,
    isDirty: isEditorDirty,
    save: handleSave,
  });

  const discardChanges = useCallback(() => {
    if (!ownerIsCurrentRef.current) return;
    discardedRef.current = true;
    discardVersionRef.current += 1;
    autoSave.cancel();
    if (draftRef.current) clearFileDraft(owner.conversationId, owner.path, draftRef.current);
    draftRef.current = null;
    discardAndApplyExternal();
  }, [autoSave, owner, discardAndApplyExternal]);
  useEffect(() => {
    if (!discardRef) return;
    discardRef.current = discardChanges;
    return () => {
      if (discardRef.current === discardChanges) discardRef.current = null;
    };
  }, [discardRef, discardChanges]);

  useEffect(() => {
    if (ownerIsCurrent && isDirty) discardedRef.current = false;
  }, [ownerIsCurrent, isDirty]);

  // Freeze the outgoing file's server state once props move to another file.
  const draftStateRef = useRef({
    getContent,
    isEditorDirty,
    getServerState,
    serverState: getServerState(),
  });
  if (ownerIsCurrent) {
    draftStateRef.current = {
      getContent,
      isEditorDirty,
      getServerState,
      serverState: getServerState(),
    };
  }
  useEffect(
    () => () => {
      if (discardedRef.current) {
        autoSave.cancel();
        return;
      }
      const draftState = draftStateRef.current;
      if (draftState.isEditorDirty()) {
        draftRef.current = rememberFileDraft(owner.conversationId, owner.path, {
          content: draftState.getContent(),
          ...(ownerIsCurrentRef.current ? draftState.getServerState() : draftState.serverState),
        });
      } else if (draftRef.current) {
        clearFileDraft(owner.conversationId, owner.path, draftRef.current);
      }
      autoSave.flushOnUnmount();
    },
    [autoSave, owner],
  );

  useEffect(() => {
    if (ownerIsCurrent && !isDirty && draftRef.current) {
      clearFileDraft(owner.conversationId, owner.path, draftRef.current);
      draftRef.current = null;
    }
  }, [owner, ownerIsCurrent, isDirty]);

  // Flush edits accumulated while auto-save was blocked, once it's eligible
  // again (the workspace is reachable again, or the conflict is resolved via
  // "Keep mine").
  const prevAutoSaveEnabledRef = useRef(autoSaveEnabled);
  useEffect(() => {
    const wasEnabled = prevAutoSaveEnabledRef.current;
    prevAutoSaveEnabledRef.current = autoSaveEnabled;
    if (!wasEnabled && autoSaveEnabled && isDirty) autoSave.flush();
  }, [autoSaveEnabled, isDirty, autoSave]);

  return { autoSave, saveDisabled, writeFile, claimDraft, discardChanges };
}
