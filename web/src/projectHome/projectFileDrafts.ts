import { z } from "zod";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";
import { draftOwner, SIGNED_OUT_DRAFT_OWNER } from "@/lib/workspaceDraftOwner";
import { randomUUID } from "@/lib/randomUUID";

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
// Keep this window's revisions usable while sessionStorage refuses reads or writes.
const memoryDrafts = new Map<string, ProjectFileDraft | null>();
// Only these cached revisions still need to be written after storage recovers.
const unstoredDrafts = new Set<string>();
const submissions = new Map<string, Promise<boolean>>();
const acknowledgements = new Map<
  string,
  Set<(revision: string | undefined, draft: ProjectFileDraft, commentId?: string) => boolean>
>();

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

export function readProjectFileDraft(
  projectId: string,
  fileId: string,
  owner = draftOwner(),
  onReadError?: () => void,
): ProjectFileDraft | null {
  if (owner === SIGNED_OUT_DRAFT_OWNER) return null;
  const id = key(projectId, fileId, owner);
  let readFailed = false;
  const stored =
    drafts
      .loadAll((failed) => {
        if (failed === undefined || failed === id) {
          readFailed = true;
          onReadError?.();
        }
      })
      .find((draft) => draft.key === id)?.value ?? null;
  if (readFailed) return memoryDrafts.get(id) ?? null;
  if (unstoredDrafts.has(id)) {
    const current = memoryDrafts.get(id) ?? null;
    saveProjectFileDraft(projectId, fileId, current, owner);
    return current;
  }
  memoryDrafts.set(id, stored);
  return stored;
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
  memoryDrafts.set(id, value);
  if (outcome === "saved") unstoredDrafts.delete(id);
  else unstoredDrafts.add(id);
  return outcome;
}

function retainedDraft(draft: ProjectFileDraft) {
  return draft.body || Object.keys(draft.edits).length ? draft : null;
}

function applyDraftUpdate(current: ProjectFileDraft, patch: Partial<ProjectFileDraft>) {
  const next = { ...current, ...patch };
  if (
    next.body !== current.body ||
    JSON.stringify(next.selection) !== JSON.stringify(current.selection)
  ) {
    next.revision = randomUUID();
  }
  if (next.edits !== current.edits) {
    next.editRevisions = { ...current.editRevisions };
    for (const id of new Set([...Object.keys(current.edits), ...Object.keys(next.edits)])) {
      if (next.edits[id] === undefined) {
        const { [id]: _removed, ...remaining } = next.editRevisions;
        next.editRevisions = remaining;
      } else if (next.edits[id] !== current.edits[id]) next.editRevisions[id] = randomUUID();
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
  mode: "update" | "acknowledge" = "update",
) {
  const draftKey = key(projectId, fileId, owner);
  let readFailed = false;
  const stored = readProjectFileDraft(projectId, fileId, owner, () => {
    readFailed = true;
  });
  const existing =
    stored ??
    ((readFailed && !memoryDrafts.has(draftKey)) || owner === SIGNED_OUT_DRAFT_OWNER
      ? fallback
      : null);
  const current: ProjectFileDraft = {
    body: "",
    selection: null,
    edits: {},
    ...existing,
  };
  if (mode === "acknowledge" && !existing) return current;
  const patch = typeof value === "function" ? value(current) : value;
  if (mode === "acknowledge" && !Object.keys(patch).length) return current;
  const next = applyDraftUpdate(current, patch);
  const retained = retainedDraft(next);
  if (readFailed) {
    memoryDrafts.set(draftKey, retained);
    unstoredDrafts.add(draftKey);
    return next;
  }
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
  listener: (revision: string | undefined, draft: ProjectFileDraft, commentId?: string) => boolean,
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
      return { body: "", selection: null };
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

/** A successful PATCH acknowledges only its submitted edit, even after its card unmounts. */
export function acknowledgeProjectFileEditDraft(
  projectId: string,
  fileId: string,
  owner: string,
  commentId: string,
  revision: string | undefined,
  fallback?: ProjectFileDraft | null,
) {
  let cleared = false;
  const next = updateProjectFileDraft(
    projectId,
    fileId,
    (current) => {
      if (current.editRevisions?.[commentId] !== revision) return {};
      cleared = true;
      const { [commentId]: _removed, ...edits } = current.edits;
      return { edits };
    },
    owner,
    owner === SIGNED_OUT_DRAFT_OWNER ? fallback : undefined,
    "acknowledge",
  );
  if (cleared) {
    for (const listener of acknowledgements.get(key(projectId, fileId, owner)) ?? [])
      listener(revision, next, commentId);
  }
  return cleared;
}
