// A comment's time, linking to the comment as GitHub's does, so it can be opened, copied with the
// browser's own Copy Link, or opened in a new tab. A comment with no link of its own shows plain text.

import type { ReactNode } from "react";
import { cn } from "@/lib/utils";
import type { PullRequestCommentActions } from "./PullRequestCommentActions";

export function CommentTimeLink({
  actions,
  dateTime,
  title,
  className,
  children,
}: {
  actions: Pick<PullRequestCommentActions, "permalink" | "onTimeClick">;
  /** The time as an ISO string, for the `<time>` element. */
  dateTime?: string;
  /** The full date, shown on hover. */
  title: string;
  className?: string;
  children: ReactNode;
}) {
  const time = (
    <time dateTime={dateTime} title={title}>
      {children}
    </time>
  );
  if (!actions.permalink) return <span className={className}>{time}</span>;
  return (
    <a
      href={actions.permalink}
      target="_blank"
      rel="noopener noreferrer"
      className={cn(
        "rounded-sm underline-offset-2 hover:text-foreground hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
        className,
      )}
      onClick={actions.onTimeClick}
    >
      {time}
    </a>
  );
}
