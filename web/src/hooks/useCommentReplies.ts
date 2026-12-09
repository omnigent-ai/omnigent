import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { ApiError, apiErrorFromResponse } from "@/lib/sessionsApi";

export interface CommentReply {
  id: string;
  comment_id: string;
  conversation_id: string;
  author_kind: "user" | "agent";
  body: string;
  created_by: string | null;
  /** Epoch microseconds. */
  created_at: number;
}

interface CommentReplyPage {
  replies: CommentReply[];
  next_cursor: { created_at: number; id: string } | null;
}

const REPLY_PAGE_SIZE = 100;
const MAX_REPLY_PAGES = Math.ceil(200 / REPLY_PAGE_SIZE);

function repliesUrl(sessionId: string, commentId: string) {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/comments/${encodeURIComponent(commentId)}/replies`;
}

async function replyResponse(response: Response) {
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}

export function useCommentReplies(
  sessionId: string,
  commentId: string,
  enabled = true,
  updatedAt?: number,
) {
  return useQuery<CommentReply[]>({
    // A parent fingerprint advance supersedes even an unfinished first read.
    queryKey: ["comments", sessionId, "replies", commentId, updatedAt],
    placeholderData: (previous) => previous,
    enabled,
    queryFn: async ({ signal }): Promise<CommentReply[]> => {
      const replies: CommentReply[] = [];
      let cursor: { created_at: number; id: string } | null = null;
      // Each page needs the preceding cursor; the thread contains at most 200 replies.
      /* eslint-disable no-await-in-loop */
      for (let pageIndex = 0; pageIndex < MAX_REPLY_PAGES; pageIndex++) {
        const params = new URLSearchParams({ limit: String(REPLY_PAGE_SIZE) });
        if (cursor) {
          params.set("after_created_at", String(cursor.created_at));
          params.set("after_id", cursor.id);
        }
        const page: CommentReplyPage = await replyResponse(
          await authenticatedFetch(`${repliesUrl(sessionId, commentId)}?${params}`, { signal }),
        );
        const next = page.next_cursor;
        if (
          next &&
          cursor &&
          (next.created_at < cursor.created_at ||
            (next.created_at === cursor.created_at && next.id <= cursor.id))
        )
          break;
        replies.push(...page.replies);
        if (!next) break;
        cursor = next;
      }
      /* eslint-enable no-await-in-loop */
      return replies;
    },
  });
}

export function useAddCommentReply(sessionId: string, commentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body: string): Promise<CommentReply> =>
      replyResponse(
        await authenticatedFetch(repliesUrl(sessionId, commentId), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ body }),
        }),
      ),
    onSuccess: async (reply) => {
      const queryKey = ["comments", sessionId, "replies", commentId];
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueriesData<CommentReply[]>(
        { queryKey },
        (previous) => previous && [...previous.filter((item) => item.id !== reply.id), reply],
      );
      void queryClient.invalidateQueries({ queryKey: ["comments", sessionId] });
    },
  });
}

export function useDeleteCommentReply(sessionId: string, commentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (replyId: string): Promise<{ deleted: true }> =>
      replyResponse(
        await authenticatedFetch(
          `${repliesUrl(sessionId, commentId)}/${encodeURIComponent(replyId)}`,
          {
            method: "DELETE",
          },
        ),
      ),
    onSuccess: async (_result, replyId) => {
      const queryKey = ["comments", sessionId, "replies", commentId];
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueriesData<CommentReply[]>({ queryKey }, (previous) =>
        previous?.filter((reply) => reply.id !== replyId),
      );
      void queryClient.invalidateQueries({ queryKey: ["comments", sessionId] });
    },
    onError: async (error) => {
      if (error instanceof ApiError && error.status === 404) {
        await queryClient.cancelQueries({
          queryKey: ["comments", sessionId, "replies", commentId],
        });
        void queryClient.invalidateQueries({ queryKey: ["comments", sessionId] });
      }
    },
  });
}
