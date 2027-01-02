// The merge dialog's commit message, as on GitHub's merge box: a title and an optional
// description, starting from GitHub's own default for a merge or squash commit.

import { useId } from "react";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import type {
  PullRequestMergeCommitMessage,
  PullRequestMergeMethod,
  usePullRequestMergeCommitMessages,
} from "@/newPullRequestPage/hooks/usePullRequests";

/** GitHub's limit on a pull request body, which a squash message often repeats. */
const MAX_COMMIT_BODY_CHARACTERS = 65536;

/** The methods that make a commit to name; a rebase replays the PR's own commits. */
export function takesCommitMessage(method: PullRequestMergeMethod | null): boolean {
  return method === "merge" || method === "squash";
}

/** What the user typed over GitHub's default, by field; an untouched field is absent. */
export type CommitMessageEdits = Partial<PullRequestMergeCommitMessage>;

/**
 * The title and body a merge sends: only a field the user changed from GitHub's default, so
 * an untouched message stays GitHub's. A field GitHub gave no default for starts blank.
 */
export function editedCommitMessage(
  defaults: PullRequestMergeCommitMessage | undefined,
  edits: CommitMessageEdits,
): { commitTitle?: string; commitBody?: string } {
  const sent: { commitTitle?: string; commitBody?: string } = {};
  if (edits.title !== undefined && edits.title !== (defaults?.title ?? "")) {
    sent.commitTitle = edits.title;
  }
  if (edits.body !== undefined && edits.body !== (defaults?.body ?? "")) {
    sent.commitBody = edits.body;
  }
  return sent;
}

/** Why the edited message can't be sent, or null when it can. */
export function commitMessageProblem(edits: CommitMessageEdits): string | null {
  return edits.title !== undefined && !edits.title.trim() ? "Enter a commit title." : null;
}

/**
 * The commit title and description for a merge or squash. Shows nothing where the host
 * can't send a chosen message, so an edit is never dropped on the way.
 */
export function MergeCommitMessageFields({
  messages,
  method,
  edits,
  disabled,
  onChange,
}: {
  messages: ReturnType<typeof usePullRequestMergeCommitMessages>;
  method: PullRequestMergeMethod | null;
  edits: CommitMessageEdits;
  disabled: boolean;
  onChange: (edits: CommitMessageEdits) => void;
}) {
  const captionId = useId();
  if (!takesCommitMessage(method)) return null;
  if (messages.isPending) {
    return (
      <p role="status" className="text-ui text-muted-foreground">
        Loading commit message…
      </p>
    );
  }
  // An older host leaves the messages out; GitHub's default applies there.
  if (messages.isError || !messages.data) return null;
  const defaults = method ? messages.data[method] : undefined;
  const title = edits.title ?? defaults?.title ?? "";
  const body = edits.body ?? defaults?.body ?? "";
  const problem = commitMessageProblem(edits);
  return (
    <div role="group" aria-labelledby={captionId} className="flex flex-col gap-2">
      <span id={captionId} className="text-ui text-muted-foreground">
        Commit message
      </span>
      <Input
        aria-label="Commit title"
        aria-invalid={problem ? true : undefined}
        placeholder="Commit title"
        value={title}
        disabled={disabled}
        onChange={(event) => onChange({ ...edits, title: event.target.value })}
      />
      <Textarea
        aria-label="Commit description"
        placeholder="Add an optional extended description…"
        className="max-h-60 overflow-y-auto"
        maxLength={MAX_COMMIT_BODY_CHARACTERS}
        value={body}
        disabled={disabled}
        onChange={(event) => onChange({ ...edits, body: event.target.value })}
      />
      {problem && (
        <p role="alert" className="text-ui text-destructive">
          {problem}
        </p>
      )}
    </div>
  );
}
