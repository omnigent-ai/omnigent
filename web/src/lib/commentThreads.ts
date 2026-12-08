import type { Comment } from "@/hooks/useComments";
import type { CommentReply } from "@/hooks/useCommentReplies";

export const COMMENT_THREAD_LANGUAGE = "omnigent-comment-thread";

export interface CommentThreadSnapshot {
  v: 1;
  comment: Pick<
    Comment,
    | "id"
    | "path"
    | "anchor_content"
    | "start_index"
    | "end_index"
    | "body"
    | "created_by"
    | "status"
  >;
  replies: Pick<CommentReply, "author_kind" | "created_by" | "created_at" | "body">[];
  omitted: number;
}

function nullableString(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function nonnegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

/** Validate the versioned snapshot and leave agent instructions out of display data. */
export function parseCommentThread(code: string): CommentThreadSnapshot | null {
  try {
    const value = JSON.parse(code);
    if (!value || value.v !== 1 || typeof value.instruction !== "string") return null;
    const comment = value.comment;
    if (
      !comment ||
      typeof comment.id !== "string" ||
      !comment.id ||
      typeof comment.path !== "string" ||
      !comment.path ||
      !nullableString(comment.anchor_content) ||
      !nonnegativeInteger(comment.start_index) ||
      !nonnegativeInteger(comment.end_index) ||
      comment.end_index < comment.start_index ||
      typeof comment.body !== "string" ||
      !nullableString(comment.created_by) ||
      (comment.status !== "draft" && comment.status !== "addressed") ||
      !nonnegativeInteger(value.omitted) ||
      !Array.isArray(value.replies) ||
      value.replies.length > 20 ||
      !value.replies.every((reply: unknown) => {
        if (!reply || typeof reply !== "object") return false;
        const item = reply as Record<string, unknown>;
        return (
          (item.author_kind === "user" || item.author_kind === "agent") &&
          nullableString(item.created_by) &&
          nonnegativeInteger(item.created_at) &&
          typeof item.body === "string"
        );
      })
    )
      return null;
    return {
      v: 1,
      comment: {
        id: comment.id,
        path: comment.path,
        anchor_content: comment.anchor_content,
        start_index: comment.start_index,
        end_index: comment.end_index,
        body: comment.body,
        created_by: comment.created_by,
        status: comment.status,
      },
      replies: value.replies.map((reply: CommentThreadSnapshot["replies"][number]) => ({
        author_kind: reply.author_kind,
        created_by: reply.created_by,
        created_at: reply.created_at,
        body: reply.body,
      })),
      omitted: value.omitted,
    };
  } catch {
    return null;
  }
}

/** Find complete top-level thread fences before whole-message Markdown size guards. */
export function commentThreadEnvelopes(text: string) {
  const envelopes: { start: number; end: number; thread: CommentThreadSnapshot }[] = [];
  let open: { start: number; contentStart: number; delimiter: string; language: string } | null =
    null;
  const fences = /^ {0,3}((?:[-+*]|\d{1,9}[.)])[ \t]+)?(`{3,}|~{3,})([^\r\n]*)\r?$/gm;
  for (const match of text.matchAll(fences)) {
    const delimiter = match[2]!;
    const language = match[3]!.trim();
    if (!open) {
      if (delimiter[0] === "`" && language.includes("`")) continue;
      open = {
        start: match.index,
        contentStart: match.index + match[0].length + 1,
        delimiter,
        language: match[1] ? "" : language,
      };
    } else if (
      language === "" &&
      delimiter[0] === open.delimiter[0] &&
      delimiter.length >= open.delimiter.length
    ) {
      if (open.language === COMMENT_THREAD_LANGUAGE) {
        const thread = parseCommentThread(text.slice(open.contentStart, match.index));
        if (thread)
          envelopes.push({ start: open.start, end: match.index + match[0].length, thread });
      }
      open = null;
    }
  }
  return envelopes;
}
