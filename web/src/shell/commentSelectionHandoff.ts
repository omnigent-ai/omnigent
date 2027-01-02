// A selection to comment on, handed from a view that can't host comments (the Changes review) to
// the file's viewer, which applies it once its text has loaded.

import { useEffect, useRef } from "react";
import { toast } from "sonner";

import type { ActiveSelection } from "./codeViewerHelpers";
import { anchorStartIn } from "./commentAnchoring";
import type { FilePosition } from "./FileViewerContext";
import { selectedLineRange } from "./reviewComments";

/** A selection in `path`'s text, as it was when it was made, for one visit of that file. */
export interface CommentSelectionRequest {
  /** Fresh per request, so taking an older one never consumes a newer one. */
  id: string;
  path: string;
  start_index: number;
  end_index: number;
  anchor_content: string;
  /** The file's text the offsets were taken in. */
  text: string;
  /** When the reader asked to comment, as `Date.now()`: a read that ended earlier may predate `text`. */
  madeAt: number;
}

export type CommentSelectionOutcome =
  | { kind: "apply"; selection: ActiveSelection }
  /** The selected text isn't in the file as it is now. */
  | { kind: "moved" };

/** The selection to make active in `content`, the file as the viewer has it now. */
export function resolveCommentSelection(
  request: CommentSelectionRequest,
  content: string,
): CommentSelectionOutcome {
  const { anchor_content: anchor } = request;
  const start =
    content === request.text
      ? request.start_index
      : anchor
        ? anchorStartIn(content, anchor, request.start_index)
        : -1;
  const end = start + anchor.length;
  // The snapshot's offsets or a remapped start may not select the anchor in this text: check.
  if (!anchor || start < 0 || end > content.length || content.slice(start, end) !== anchor) {
    return { kind: "moved" };
  }
  return {
    kind: "apply",
    selection: { start_index: start, end_index: end, anchor_content: anchor },
  };
}

/** The lines a request selects, cited so the viewer opens the file's source on them. */
export function commentSelectionLines(request: CommentSelectionRequest): FilePosition | undefined {
  // Lines keep their line breaks, as the review's current-version lines do.
  const lines = request.text.match(/[^\n]*\n|[^\n]+/g) ?? [""];
  const range = selectedLineRange(lines, request.start_index, request.end_index);
  if (!range) return undefined;
  return range.end > range.start
    ? { line: range.start, endLine: range.end }
    : { line: range.start };
}

export const COMMENT_SELECTION_MOVED =
  "The selected text has changed since; select it again to comment.";

/** Why a new selection didn't replace the comment being written. */
export const FINISH_COMMENT_FIRST = "Post or clear the comment you're writing first.";

// Taken requests, so a view that remounts, or the next one to show the file, never reapplies one.
const takenRequests = new WeakSet<CommentSelectionRequest>();

/** A file as its view has it, for {@link useCommentSelectionRequest}. */
export interface CommentSelectionFile {
  /** Its settled text, or null while it loads or can't take the selection yet. */
  content: string | null;
  /** When that text was read, as its query's `dataUpdatedAt`. */
  readAt: number;
  /** Reads the file again. */
  reread: () => void;
}

/**
 * Applies `request` once to `path`'s view, when the file's settled text is known. A copy that
 * differs from the request's text and was read before the request was made, such as a prefetch
 * or a hidden tab's, is read again first; a failed read leaves the request for the next one.
 */
export function useCommentSelectionRequest(
  request: CommentSelectionRequest | undefined,
  path: string,
  { content, readAt, reread }: CommentSelectionFile,
  apply: (selection: ActiveSelection) => void,
): void {
  const applyRef = useRef(apply);
  const rereadRef = useRef(reread);
  useEffect(() => {
    applyRef.current = apply;
    rereadRef.current = reread;
  });
  // The request this view has reread the file for, so it rereads at most once per request.
  const rereadFor = useRef<CommentSelectionRequest | null>(null);
  useEffect(() => {
    if (!request || request.path !== path || content === null || takenRequests.has(request)) return;
    if (content !== request.text && readAt < request.madeAt) {
      if (rereadFor.current !== request) {
        rereadFor.current = request;
        rereadRef.current();
      }
      return;
    }
    takenRequests.add(request);
    const outcome = resolveCommentSelection(request, content);
    if (outcome.kind === "moved") toast.error(COMMENT_SELECTION_MOVED);
    else applyRef.current(outcome.selection);
  }, [request, path, content, readAt]);
}
