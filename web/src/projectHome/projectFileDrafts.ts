import { z } from "zod";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";
import { draftOwner, SIGNED_OUT_DRAFT_OWNER } from "@/lib/workspaceDraftOwner";
import { randomUUID } from "@/lib/randomUUID";
import { hashText } from "@/lib/textHash";

const schema = z.object({
  body: z.string(),
  revision: z.string().optional(),
  edits: z.record(z.string(), z.string()).default({}),
  editRevisions: z.record(z.string(), z.string()).optional(),
  selection: z
    .object({
      start_index: z.number().int().nonnegative(),
      end_index: z.number().int().nonnegative(),
      anchor_content: z.string(),
      comment_id: z.string().optional(),
    })
    .nullable(),
});
export type ProjectFileDraft = z.infer<typeof schema>;
const drafts = createWindowDrafts({ namespace: "project-file-comments", schema });
const pendingAcknowledgements = createWindowDrafts({
  namespace: "project-file-comment-acknowledgements",
  schema: z.union([
    z.object({ deleted: z.literal(true), commentId: z.string() }),
    z.object({
      commentId: z.string().optional(),
      revision: z.string().optional(),
      selection: schema.shape.selection.optional(),
      bodyHash: z.string(),
    }),
  ]),
});

// After a refused first read, only local changes can override the unseen draft.
interface PartialDraft {
  state: "partial";
  value: ProjectFileDraft;
  bodyChanged: boolean;
  selectionChanged: boolean;
  changedEdits: Set<string>;
}
type CachedDraft = PartialDraft | { state: "saved" | "unsaved"; value: ProjectFileDraft | null };
const memoryDrafts = new Map<string, CachedDraft>();
const submissions = new Map<string, Promise<boolean>>();
export const DELETED_PROJECT_FILE_COMMENT = Symbol("deleted project file comment");
type EditAcknowledgement = string | undefined | typeof DELETED_PROJECT_FILE_COMMENT;
type DraftListener = (
  revision: EditAcknowledgement,
  draft: ProjectFileDraft,
  commentId?: string,
) => boolean;
const acknowledgements = new Map<string, Set<DraftListener>>();

function key(projectId: string, fileId: string, owner: string) {
  return JSON.stringify([owner, projectId, fileId]);
}

export function getProjectFileDraftSubmission(
  projectId: string,
  fileId: string,
  owner: string,
  revision: string | undefined,
) {
  return submissions.get(JSON.stringify([key(projectId, fileId, owner), revision]));
}

/** Share one revision's POST across viewer remounts until its acknowledgement settles. */
export function submitProjectFileDraft(
  projectId: string,
  fileId: string,
  owner: string,
  revision: string | undefined,
  submit: () => Promise<boolean>,
) {
  const id = JSON.stringify([key(projectId, fileId, owner), revision]);
  const pending = submissions.get(id);
  if (pending) return pending;
  const submission = Promise.resolve()
    .then(submit)
    .finally(() => submissions.delete(id));
  submissions.set(id, submission);
  return submission;
}

function draftRevision(draft: ProjectFileDraft, commentId?: string) {
  return commentId === undefined ? draft.revision : draft.editRevisions?.[commentId];
}

function draftBodyHash(draft: ProjectFileDraft, commentId?: string) {
  const body = commentId === undefined ? draft.body : draft.edits[commentId];
  return body === undefined ? undefined : hashText(body.trim());
}

function clearDraftForm(draft: ProjectFileDraft, commentId?: string) {
  if (commentId === undefined) return { body: "", selection: null };
  const { [commentId]: _removed, ...edits } = draft.edits;
  return { edits };
}

export function readProjectFileDraft(
  projectId: string,
  fileId: string,
  owner = draftOwner(),
  onReadError?: () => void,
): ProjectFileDraft | null {
  if (owner === SIGNED_OUT_DRAFT_OWNER) return null;
  const id = key(projectId, fileId, owner);
  let readFailed = false;
  const acknowledgementPrefix = `${id}:`;
  function reportFailure(failed?: string) {
    if (failed === undefined || failed === id || failed.startsWith(acknowledgementPrefix)) {
      readFailed = true;
      onReadError?.();
    }
  }
  const stored = drafts.loadAll(reportFailure).find((draft) => draft.key === id)?.value ?? null;
  const cached = memoryDrafts.get(id);
  const pending =
    readFailed || cached?.state === "saved"
      ? []
      : pendingAcknowledgements
          .loadAll(reportFailure)
          .filter((entry) => entry.key.startsWith(acknowledgementPrefix));
  if (readFailed) return cached?.value ? retainedDraft(cached.value) : null;

  let current = stored;
  for (const { value } of pending) {
    if (!current) break;
    if (
      !("deleted" in value) &&
      (!value.revision ||
        draftRevision(current, value.commentId) !== value.revision ||
        (value.commentId === undefined &&
          JSON.stringify(current.selection) !== JSON.stringify(value.selection)) ||
        draftBodyHash(current, value.commentId) !== value.bodyHash)
    )
      continue;
    current = retainedDraft(applyDraftUpdate(current, clearDraftForm(current, value.commentId)));
  }
  if (cached?.state === "partial") current = mergeDraft(current, cached);
  if (cached?.state === "unsaved") current = cached.value;
  if (current === stored) memoryDrafts.set(id, { state: "saved", value: stored });
  else if (saveProjectFileDraft(projectId, fileId, current, owner) !== "saved") return current;
  for (const entry of pending) pendingAcknowledgements.save(entry.key, null);
  return current;
}

export function saveProjectFileDraft(
  projectId: string,
  fileId: string,
  value: ProjectFileDraft | null,
  owner = draftOwner(),
) {
  if (owner === SIGNED_OUT_DRAFT_OWNER) return;
  const id = key(projectId, fileId, owner);
  const outcome = drafts.save(id, value);
  memoryDrafts.set(id, { state: outcome === "saved" ? "saved" : "unsaved", value });
  return outcome;
}

function retainedDraft(draft: ProjectFileDraft) {
  return draft.body || Object.keys(draft.edits).length ? draft : null;
}

function mergeDraft(stored: ProjectFileDraft | null, partial: PartialDraft) {
  if (!stored) return retainedDraft(partial.value);
  const { value, bodyChanged, selectionChanged, changedEdits } = partial;
  function mergeEdits(saved?: Record<string, string>, local?: Record<string, string>) {
    const merged = Object.fromEntries(
      Object.entries(saved ?? {}).filter(([id]) => !changedEdits.has(id)),
    );
    for (const id of changedEdits) {
      if (local?.[id] !== undefined) merged[id] = local[id];
    }
    return merged;
  }
  return retainedDraft({
    body: bodyChanged ? value.body : stored.body,
    selection: selectionChanged ? value.selection : stored.selection,
    revision: bodyChanged || selectionChanged ? value.revision : stored.revision,
    edits: mergeEdits(stored.edits, value.edits),
    editRevisions: mergeEdits(stored.editRevisions, value.editRevisions),
  });
}

function applyDraftUpdate(
  current: ProjectFileDraft,
  patch: Partial<ProjectFileDraft>,
  partial?: PartialDraft,
) {
  const next = { ...current, ...patch };
  const bodyChanged = next.body !== current.body;
  const selectionChanged = JSON.stringify(next.selection) !== JSON.stringify(current.selection);
  if (bodyChanged || selectionChanged) {
    if (partial) {
      partial.bodyChanged ||= bodyChanged;
      partial.selectionChanged ||= selectionChanged;
    }
    next.revision = randomUUID();
  }
  if (next.edits !== current.edits) {
    next.editRevisions = { ...current.editRevisions };
    for (const id of new Set([...Object.keys(current.edits), ...Object.keys(next.edits)])) {
      if (next.edits[id] === current.edits[id]) continue;
      partial?.changedEdits.add(id);
      if (next.edits[id] === undefined) {
        const { [id]: _removed, ...remaining } = next.editRevisions;
        next.editRevisions = remaining;
      } else next.editRevisions[id] = randomUUID();
    }
  }
  return next;
}

/** Update one unsent form without erasing another form on the same document. */
export function updateProjectFileDraft(
  projectId: string,
  fileId: string,
  value: Partial<ProjectFileDraft> | ((current: ProjectFileDraft) => Partial<ProjectFileDraft>),
  owner = draftOwner(),
  fallback?: ProjectFileDraft | null,
  mode: "update" | "acknowledge" | "delete" = "update",
  commentId?: string,
) {
  const draftKey = key(projectId, fileId, owner);
  let readFailed = false;
  const stored = readProjectFileDraft(projectId, fileId, owner, () => {
    readFailed = true;
  });
  const cached = memoryDrafts.get(draftKey);
  const existing =
    stored ?? ((readFailed && !cached) || owner === SIGNED_OUT_DRAFT_OWNER ? fallback : null);
  const current: ProjectFileDraft = {
    body: "",
    selection: null,
    edits: {},
    ...existing,
  };
  if (mode === "acknowledge" && !existing) return current;
  const patch = typeof value === "function" ? value(current) : value;
  if (mode === "acknowledge" && !Object.keys(patch).length) return current;
  if (readFailed && (!cached || cached.state === "partial")) {
    const partial: PartialDraft = cached ?? {
      state: "partial",
      value: current,
      bodyChanged: false,
      selectionChanged: false,
      changedEdits: new Set(),
    };
    partial.value = applyDraftUpdate(current, patch, partial);
    memoryDrafts.set(draftKey, partial);
    const markerKey = `${draftKey}:${JSON.stringify(commentId ?? null)}`;
    if (mode === "delete" && commentId !== undefined) {
      // An unseen edit is absent from both local maps. Track its removal explicitly.
      partial.changedEdits.add(commentId);
      pendingAcknowledgements.save(markerKey, { deleted: true, commentId });
    } else if (mode === "acknowledge") {
      // Apply this clear only through the revision check on recovery.
      if (commentId === undefined) {
        partial.bodyChanged = false;
        partial.selectionChanged = false;
      } else partial.changedEdits.delete(commentId);
      const revision = draftRevision(current, commentId);
      const bodyHash = draftBodyHash(current, commentId);
      if (revision && bodyHash !== undefined) {
        pendingAcknowledgements.save(markerKey, {
          commentId,
          revision,
          selection: commentId === undefined ? current.selection : undefined,
          bodyHash,
        });
      }
    }
    return partial.value;
  }
  const next = applyDraftUpdate(current, patch);
  const retained = retainedDraft(next);
  const outcome = saveProjectFileDraft(projectId, fileId, retained, owner);
  if (mode === "acknowledge" && outcome === "failed" && typeof value === "function") {
    // Unsaved text may exceed quota. Recheck the submitted revision against the last save.
    const persisted = drafts.loadAll().find((draft) => draft.key === draftKey)?.value;
    if (!persisted) return next;
    const acknowledgement = value(persisted);
    if (Object.keys(acknowledgement).length) {
      drafts.save(draftKey, retainedDraft(applyDraftUpdate(persisted, acknowledgement)));
    }
  }
  return next;
}

/** A reopened viewer can acknowledge its unchanged submitted form without clearing a newer one. */
export function subscribeProjectFileDraftAcknowledgement(
  projectId: string,
  fileId: string,
  owner: string,
  listener: DraftListener,
) {
  const id = key(projectId, fileId, owner);
  const listeners = acknowledgements.get(id) ?? new Set();
  acknowledgements.set(id, listeners);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) acknowledgements.delete(id);
  };
}

export function acknowledgeProjectFileDraft(
  projectId: string,
  fileId: string,
  owner: string,
  revision: string | undefined,
  body: string,
) {
  let cleared = false;
  if (owner === SIGNED_OUT_DRAFT_OWNER) {
    for (const listener of acknowledgements.get(key(projectId, fileId, owner)) ?? [])
      cleared = listener(revision, { body: "", selection: null, edits: {} }) || cleared;
    return cleared;
  }
  const next = updateProjectFileDraft(
    projectId,
    fileId,
    (current) => {
      if (current.revision !== revision || current.body.trim() !== body) return {};
      cleared = true;
      return clearDraftForm(current);
    },
    owner,
    undefined,
    "acknowledge",
  );
  if (cleared) {
    for (const listener of acknowledgements.get(key(projectId, fileId, owner)) ?? [])
      listener(revision, next);
  }
  return cleared;
}

/** PATCH clears its submitted revision. DELETE retires every edit of the removed comment. */
export function acknowledgeProjectFileEditDraft(
  projectId: string,
  fileId: string,
  owner: string,
  commentId: string,
  revision: EditAcknowledgement,
  fallback?: ProjectFileDraft | null,
) {
  const deleted = revision === DELETED_PROJECT_FILE_COMMENT;
  let cleared = false;
  const next = updateProjectFileDraft(
    projectId,
    fileId,
    (current) => {
      if (!deleted && current.editRevisions?.[commentId] !== revision) return {};
      cleared = true;
      return clearDraftForm(current, commentId);
    },
    owner,
    owner === SIGNED_OUT_DRAFT_OWNER ? fallback : undefined,
    deleted ? "delete" : "acknowledge",
    commentId,
  );
  if (cleared) {
    for (const listener of acknowledgements.get(key(projectId, fileId, owner)) ?? [])
      listener(revision, next, commentId);
  }
  return cleared;
}
