import { z } from "zod";
import { createWindowDrafts } from "@/pullRequestReviews/reviewDraftStorage";
import { draftOwner, SIGNED_OUT_DRAFT_OWNER } from "@/lib/workspaceDraftOwner";

const schema = z.object({
  body: z.string(),
  edits: z.record(z.string(), z.string()).default({}),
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

function key(projectId: string, fileId: string, owner: string) {
  return JSON.stringify([owner, projectId, fileId]);
}

export function readProjectFileDraft(
  projectId: string,
  fileId: string,
  owner = draftOwner(),
): ProjectFileDraft | null {
  if (owner === SIGNED_OUT_DRAFT_OWNER) return null;
  return (
    drafts.loadAll().find((draft) => draft.key === key(projectId, fileId, owner))?.value ?? null
  );
}

export function saveProjectFileDraft(
  projectId: string,
  fileId: string,
  value: ProjectFileDraft | null,
  owner = draftOwner(),
) {
  if (owner !== SIGNED_OUT_DRAFT_OWNER) drafts.save(key(projectId, fileId, owner), value);
}

/** Update one unsent form without erasing another form on the same document. */
export function updateProjectFileDraft(
  projectId: string,
  fileId: string,
  value: Partial<ProjectFileDraft> | ((current: ProjectFileDraft) => Partial<ProjectFileDraft>),
  owner = draftOwner(),
) {
  const current: ProjectFileDraft = {
    body: "",
    selection: null,
    edits: {},
    ...readProjectFileDraft(projectId, fileId, owner),
  };
  const next = { ...current, ...(typeof value === "function" ? value(current) : value) };
  saveProjectFileDraft(
    projectId,
    fileId,
    next.body || Object.keys(next.edits).length ? next : null,
    owner,
  );
  return next;
}
