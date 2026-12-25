import type { DiffLineAnnotation, FileDiffMetadata, SelectedLineRange } from "@pierre/diffs";

import type { CommentReaction } from "@/lib/pullRequestCommentReactions";

export const PULL_REQUEST_DIFF_THEME = { dark: "github-dark", light: "github-light" } as const;

export interface ReviewThreadAnchor {
  path: string;
  side: "LEFT" | "RIGHT";
  line: number;
  start_line: number | null;
  head_sha: string;
  base_sha: string;
}

/** GitHub ranges must stay on one side and within the displayed patch. */
export function reviewSelection(
  range: SelectedLineRange,
  file: FileDiffMetadata,
): Pick<ReviewThreadAnchor, "side" | "line" | "start_line"> | null {
  if (!range.side || (range.endSide && range.endSide !== range.side)) return null;
  const start = Math.min(range.start, range.end);
  const end = Math.max(range.start, range.end);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1) return null;
  const inHunk = file.hunks.some((hunk) => {
    const offset = range.side === "deletions" ? hunk.deletionStart : hunk.additionStart;
    const count = range.side === "deletions" ? hunk.deletionCount : hunk.additionCount;
    return start >= offset && end < offset + count;
  });
  return inHunk
    ? {
        side: range.side === "deletions" ? "LEFT" : "RIGHT",
        line: end,
        start_line: start === end ? null : start,
      }
    : null;
}

export interface ReviewComment {
  id: string;
  author: string | null;
  body: string;
  created_at: string | null;
  url: string | null;
  minimized?: boolean;
  /** The viewer wrote it and GitHub lets them edit it; only a read on this Mac says. */
  can_update?: boolean;
  /** The viewer wrote it and GitHub lets them delete it; only a read on this Mac says. */
  can_delete?: boolean;
  /** A draft in the viewer's pending review, which only they can see until it's submitted. */
  pending?: boolean;
  /** The pending review a draft is in; its edit or delete is bound to that review. */
  pending_review_id?: string;
  /** Its reactions and whether the viewer may react, from this Mac's read or the host's. */
  reactions?: CommentReaction[];
  can_react?: boolean;
  /** GitHub's number for it, which the session's host reacts, edits and deletes by. */
  database_id?: number | null;
  /** The host's account wrote it; only the host's read says. */
  viewer_did_author?: boolean;
}

export interface ReviewPage<T> {
  data: T[];
  has_more: boolean;
  next_cursor: string | null;
  warning?: string;
}

export interface ReviewThread {
  id: string;
  path: string;
  side: "LEFT" | "RIGHT";
  line: number | null;
  start_line: number | null;
  start_side?: "LEFT" | "RIGHT" | null;
  original_line?: number | null;
  original_start_line?: number | null;
  subject_type: "LINE" | "FILE";
  resolved: boolean;
  outdated: boolean;
  can_reply: boolean;
  /** Whether the viewer may resolve or unresolve it; absent from older shells and the host. */
  can_resolve?: boolean;
  can_unresolve?: boolean;
  diff_hunk: string;
  comments: ReviewPage<ReviewComment>;
  /** Locally posted replies awaiting confirmation by a read. */
  pending_comment_ids?: string[];
}

export interface ReviewThreadsPage extends ReviewPage<ReviewThread> {
  head_sha: string;
  base_sha: string;
  /** The login GitHub read a first page as, where this Mac read it. */
  read_as?: string | null;
}

/** Keep identity separate from position: several conversations can share a line. */
export function reviewThreadAnnotations(
  threads: readonly ReviewThread[],
  fileDiff: FileDiffMetadata | undefined,
  matchingRevision: boolean,
): { annotations: DiffLineAnnotation<ReviewThread[]>[]; unplaced: ReviewThread[] } {
  const annotations = new Map<string, DiffLineAnnotation<ReviewThread[]>>();
  const unplaced: ReviewThread[] = [];
  for (const thread of threads) {
    const side = thread.side === "LEFT" ? "deletions" : "additions";
    const line = thread.line;
    const inHunk = fileDiff?.hunks.some((hunk) => {
      const start = side === "deletions" ? hunk.deletionStart : hunk.additionStart;
      const count = side === "deletions" ? hunk.deletionCount : hunk.additionCount;
      return line !== null && line >= start && line < start + count;
    });
    if (
      !matchingRevision ||
      !fileDiff ||
      thread.outdated ||
      thread.subject_type === "FILE" ||
      !line ||
      !inHunk ||
      (thread.side !== "LEFT" && thread.side !== "RIGHT")
    ) {
      unplaced.push(thread);
      continue;
    }
    const key = `${side}:${line}`;
    const annotation = annotations.get(key);
    if (annotation) annotation.metadata.push(thread);
    else annotations.set(key, { side, lineNumber: line, metadata: [thread] });
  }
  return { annotations: [...annotations.values()], unplaced };
}

export function mergeReviewComments(
  current: ReviewComment[],
  incoming: ReviewComment[],
): ReviewComment[] {
  const comments = new Map(current.map((comment) => [comment.id, comment]));
  for (const comment of incoming) comments.set(comment.id, comment);
  return [...comments.values()].sort((left, right) =>
    (left.created_at ?? "").localeCompare(right.created_at ?? ""),
  );
}

export function appendReviewReply(
  page: ReviewThreadsPage,
  threadId: string,
  comment: ReviewComment,
): ReviewThreadsPage {
  return {
    ...page,
    data: page.data.map((thread) =>
      thread.id === threadId
        ? {
            ...thread,
            pending_comment_ids: [...new Set([...(thread.pending_comment_ids ?? []), comment.id])],
            comments: {
              ...thread.comments,
              data: mergeReviewComments(thread.comments.data, [comment]),
            },
          }
        : thread,
    ),
  };
}
