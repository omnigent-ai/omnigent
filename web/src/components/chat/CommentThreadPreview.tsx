import { BotIcon } from "lucide-react";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import type { CommentThreadSnapshot } from "@/lib/commentThreads";
import { Link } from "@/lib/routing";
import { avatarStyle, replyName } from "@/shell/commentPresentation";
import { useScopedConversationId } from "./conversationScope";

export function CommentThreadPreview({ thread }: { thread: CommentThreadSnapshot }) {
  const sessionId = useScopedConversationId();
  const { comment, replies } = thread;
  const earlier = thread.omitted + Math.max(0, replies.length - 3);
  const query = new URLSearchParams({ file: comment.path, comment: comment.id });
  return (
    <section
      aria-label="Comment thread preview"
      className="my-2 min-w-0 rounded-md border border-border bg-background/50"
    >
      <div className="min-w-0 border-b border-border px-3 py-1.5 text-xs">
        <div className="truncate font-mono">{comment.path}</div>
        {comment.anchor_content && (
          <blockquote className="mt-1 truncate border-l-2 border-border pl-2 text-muted-foreground">
            {comment.anchor_content}
          </blockquote>
        )}
      </div>
      <div className="px-3 py-2">
        <FilePathAwareMessageResponse breaks literalHtml mode="static">
          {comment.body}
        </FilePathAwareMessageResponse>
      </div>
      {(earlier > 0 || replies.length > 0) && (
        <div className="space-y-2 border-t border-border px-3 py-2">
          {earlier > 0 && (
            <p className="text-[11px] text-muted-foreground">
              {earlier} earlier {earlier === 1 ? "reply" : "replies"}
            </p>
          )}
          {replies.slice(-3).map((reply, index) => (
            // Snapshot replies have no IDs and never reorder; identical content is valid.
            // eslint-disable-next-line react/no-array-index-key
            <div key={Math.max(0, replies.length - 3) + index} className="flex gap-2">
              <span
                className="mt-0.5 inline-flex size-4 shrink-0 items-center justify-center rounded-full text-[8px] font-semibold uppercase"
                style={reply.author_kind === "agent" ? undefined : avatarStyle(replyName(reply))}
              >
                {reply.author_kind === "agent" ? (
                  <BotIcon className="size-4 text-primary" />
                ) : (
                  replyName(reply)[0]?.toUpperCase()
                )}
              </span>
              <div className="min-w-0 flex-1">
                <div className="flex items-baseline gap-1.5 text-xs font-medium">
                  <span className="truncate">{replyName(reply)}</span>
                  {reply.author_kind === "agent" && (
                    <span className="rounded border border-primary/40 px-1 text-[9px] text-primary">
                      Agent
                    </span>
                  )}
                </div>
                <p className="mt-0.5 whitespace-pre-wrap break-words text-sm leading-relaxed">
                  {reply.body}
                </p>
              </div>
            </div>
          ))}
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-3 py-1.5 text-xs text-muted-foreground">
        <span>Asked the agent to reply in this thread</span>
        {sessionId && (
          <Link
            className="text-link hover:underline"
            to={`/c/${encodeURIComponent(sessionId)}?${query}`}
          >
            Open comment
          </Link>
        )}
      </div>
    </section>
  );
}

export function renderCommentThread(thread: CommentThreadSnapshot) {
  return <CommentThreadPreview thread={thread} />;
}
