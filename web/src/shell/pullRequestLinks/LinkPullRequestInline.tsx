// "Link a PR" in an empty Pull Requests list: the button opens a field in its place, so a
// pasted link or a typed number links in one step. It resolves and links as the picker does.

import { AlertCircleIcon } from "lucide-react";
import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { LINK_PULL_REQUEST_LABEL, usePullRequestAttachStore } from "@/store/pullRequestAttach";

import { attachPullRequestHint, attachPullRequestWaitsForRemote } from "../attachPullRequestItems";
import { useAttachPullRequestContext } from "./useAttachPullRequestContext";
import { useLinkSessionPullRequest } from "./useLinkSessionPullRequest";

export const LINK_PULL_REQUEST_INPUT_LABEL = "Pull request link or number";

export function LinkPullRequestInline({ sessionId }: { sessionId: string }) {
  const [editing, setEditing] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const opened = useRef(false);
  // Closing the field gives the keyboard back to the button it replaced.
  useEffect(() => {
    if (editing) opened.current = true;
    else if (opened.current) button.current?.focus();
  }, [editing]);
  if (!editing) {
    return (
      <Button ref={button} onClick={() => setEditing(true)}>
        {LINK_PULL_REQUEST_LABEL}
      </Button>
    );
  }
  return <LinkPullRequestForm sessionId={sessionId} onDone={() => setEditing(false)} />;
}

function LinkPullRequestForm({ sessionId, onDone }: { sessionId: string; onDone: () => void }) {
  const setDraft = usePullRequestAttachStore((state) => state.setDraft);
  const draft = usePullRequestAttachStore((state) => state.drafts[sessionId] ?? "");
  const attempt = usePullRequestAttachStore((state) => state.attempts[sessionId]);
  const { copy, context, resolveInput } = useAttachPullRequestContext(sessionId, {
    open: true,
    draft,
    // The field shows neither, so it reads neither: a pasted link links without a lookup first.
    suggestions: false,
    preview: false,
  });
  // A typed number waiting on the workspace's remotes offers nothing, not even a fuzzy match.
  const waitingForRemote = attachPullRequestWaitsForRemote(draft, context);
  const link = useLinkSessionPullRequest(sessionId, copy.prNumberPrefix);
  // Why the typed text can't link, until it changes.
  const [inputError, setInputError] = useState<{ draft: string; message: string } | null>(null);
  const pending = attempt?.status === "pending";
  const typed = draft.trim();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!typed || pending || waitingForRemote) return;
    const resolved = resolveInput(typed);
    if (resolved === null) {
      const example = copy.defaultHost ? copy.prUrlPlaceholder : null;
      setInputError({ draft, message: attachPullRequestHint(context, example) });
      return;
    }
    if ("error" in resolved) {
      setInputError({ draft, message: resolved.error });
      return;
    }
    setInputError(null);
    void link(resolved.value).then((linkedUrl) => {
      if (linkedUrl) onDone();
    });
  };

  const cancelOnEscape = (event: KeyboardEvent) => {
    if (event.key !== "Escape") return;
    // The field's own Escape, not the sidebar's.
    event.preventDefault();
    event.stopPropagation();
    onDone();
  };

  const shownInputError = inputError?.draft === draft ? inputError.message : null;
  const message =
    attempt?.status === "failed" ? (
      <p role="alert" className="flex items-start gap-1.5 text-ui text-destructive">
        <AlertCircleIcon aria-hidden className="mt-0.5 size-3.5 shrink-0" />
        <span>{attempt.message}</span>
      </p>
    ) : shownInputError ? (
      <p role="alert" className="flex items-start gap-1.5 text-ui text-destructive">
        <AlertCircleIcon aria-hidden className="mt-0.5 size-3.5 shrink-0" />
        <span>{shownInputError}</span>
      </p>
    ) : waitingForRemote ? (
      <p role="status" className="flex items-center gap-1.5 text-ui text-muted-foreground">
        <Spinner aria-hidden role="presentation" className="size-3.5" />
        Checking this workspace’s git remote…
      </p>
    ) : null;

  return (
    <form
      className="flex w-full flex-col gap-2 text-left"
      onSubmit={submit}
      onKeyDown={cancelOnEscape}
    >
      <div className="flex gap-2">
        <Input
          aria-label={LINK_PULL_REQUEST_INPUT_LABEL}
          autoFocus
          value={draft}
          onChange={(event) => setDraft(sessionId, event.target.value)}
          placeholder={`Paste a ${copy.requestName} link or type ${copy.prNumberPrefix}123`}
          className="min-w-0 flex-1"
          aria-invalid={shownInputError !== null || attempt?.status === "failed"}
        />
        <Button type="submit" disabled={!typed || pending || waitingForRemote}>
          {pending ? (
            <>
              <Spinner aria-hidden role="presentation" className="size-3.5" />
              Linking…
            </>
          ) : (
            "Link"
          )}
        </Button>
        <Button type="button" variant="outline" onClick={onDone}>
          Cancel
        </Button>
      </div>
      {message}
    </form>
  );
}
