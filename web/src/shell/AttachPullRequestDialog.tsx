import { type ReactNode, useMemo, useState } from "react";
import { AlertCircleIcon } from "lucide-react";

import { QuickPickDialog, type QuickPickItem } from "@/components/ui/quick-pick";
import { Spinner } from "@/components/ui/spinner";
import type { Conversation } from "@/hooks/useConversations";
import { usePullRequestAttachStore } from "@/store/pullRequestAttach";
import { SESSION_PULL_REQUEST_LIMIT_REASON } from "@/lib/sessionPullRequestMembership";
import { useAttachPullRequestContext } from "./pullRequestLinks/useAttachPullRequestContext";
import { useLinkSessionPullRequest } from "./pullRequestLinks/useLinkSessionPullRequest";

import {
  attachPullRequestFromInput,
  attachPullRequestHint,
  attachPullRequestSuggestions,
  attachPullRequestWaitsForRemote,
} from "./attachPullRequestItems";

function withIcon<Result>(result: Result, icon: ReactNode): Result {
  return result && typeof result === "object" && "id" in result ? { ...result, icon } : result;
}

/**
 * The shared "Link a pull request" picker. Mounted once; the PR panel and ⌘K
 * open it for a session through the attach store.
 */
export function AttachPullRequestDialog({
  conversations,
}: {
  conversations?: readonly Conversation[];
}) {
  const openSessionId = usePullRequestAttachStore((state) => state.openSessionId);
  // Keep the last session mounted so the dialog can animate closed.
  const [sessionId, setSessionId] = useState<string | null>(openSessionId);
  if (openSessionId && openSessionId !== sessionId) setSessionId(openSessionId);
  if (!sessionId) return null;
  return (
    <AttachPullRequestPicker
      key={sessionId}
      sessionId={sessionId}
      open={openSessionId === sessionId}
      conversations={conversations}
    />
  );
}

function AttachPullRequestPicker({
  sessionId,
  open,
  conversations,
}: {
  sessionId: string;
  open: boolean;
  conversations?: readonly Conversation[];
}) {
  const close = usePullRequestAttachStore((state) => state.close);
  const draft = usePullRequestAttachStore((state) => state.drafts[sessionId] ?? "");
  const setDraft = usePullRequestAttachStore((state) => state.setDraft);
  const attempt = usePullRequestAttachStore((state) => state.attempts[sessionId]);
  const { context, copy, icon, unavailableReason, preview, suggestions } =
    useAttachPullRequestContext(sessionId, { open, draft, conversations });
  const linkSessionPullRequest = useLinkSessionPullRequest(sessionId, copy.prNumberPrefix);
  const repository = context.repository;

  // A typed number waiting on the workspace's remotes offers nothing, not even a fuzzy match.
  const waitingForRemote = attachPullRequestWaitsForRemote(draft, context);
  const items = useMemo(
    () =>
      unavailableReason || waitingForRemote
        ? []
        : attachPullRequestSuggestions(context).map((item) => ({ ...item, icon })),
    [context, icon, unavailableReason, waitingForRemote],
  );

  // The attempt lives in the store, so it survives the picker closing or
  // switching sessions while the host answers.
  const handleAccept = (item: QuickPickItem<string>) => {
    const typed = usePullRequestAttachStore.getState().drafts[sessionId] ?? "";
    if (attachPullRequestWaitsForRemote(typed, context)) return "keepOpen" as const;
    void linkSessionPullRequest(item.value);
    return "keepOpen" as const;
  };

  // Linking runs through the host, so show progress and failures in the footer.
  const attachStatus =
    attempt?.status === "pending" ? (
      <span className="flex items-center gap-1.5">
        <Spinner aria-hidden role="presentation" className="size-3.5" />
        Linking…
      </span>
    ) : attempt?.status === "failed" ? (
      <span role="alert" className="flex items-center gap-1.5 text-destructive">
        <AlertCircleIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate" title={attempt.message}>
          {attempt.message}
        </span>
      </span>
    ) : context.full ? (
      <span role="status" className="flex items-center gap-1.5 text-muted-foreground">
        <AlertCircleIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate" title={SESSION_PULL_REQUEST_LIMIT_REASON}>
          {SESSION_PULL_REQUEST_LIMIT_REASON}
        </span>
      </span>
    ) : waitingForRemote ? (
      <span className="flex items-center gap-1.5">
        <Spinner aria-hidden role="presentation" className="size-3.5" />
        Checking this workspace’s git remote…
      </span>
    ) : preview.status === "loading" ? (
      <span className="flex items-center gap-1.5">
        <Spinner aria-hidden role="presentation" className="size-3.5" />
        Checking the {copy.requestName}…
      </span>
    ) : preview.status === "error" ? (
      <span className="flex items-center gap-1.5 text-muted-foreground">
        <AlertCircleIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate" title={preview.message}>
          Couldn’t check it. {preview.message}
        </span>
      </span>
    ) : suggestions.status === "loading" ? (
      <span className="flex items-center gap-1.5">
        <Spinner aria-hidden role="presentation" className="size-3.5" />
        Finding {copy.requestName}s on GitHub…
      </span>
    ) : suggestions.status === "error" ? (
      <span className="flex items-center gap-1.5 text-muted-foreground">
        <AlertCircleIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate">Couldn’t load suggestions. {suggestions.message}</span>
      </span>
    ) : null;

  // GitHub links have one shape, so show it; other providers' links vary.
  const linkHint = attachPullRequestHint(context, copy.defaultHost ? copy.prUrlPlaceholder : null);
  const placeholder = `Paste a ${copy.requestName} link or type ${copy.prNumberPrefix}123`;
  const emptyMessage =
    unavailableReason ??
    (waitingForRemote
      ? repository
        ? `Checking which server hosts ${repository} before linking ${draft.trim()}…`
        : `Checking this workspace’s repositories before linking ${draft.trim()}…`
      : draft.trim()
        ? `No matching ${copy.requestName}s. ${linkHint}`
        : `Paste a ${copy.requestName} link, or type ${copy.prNumberPrefix}123 for one in this repository.`);
  return (
    <QuickPickDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) close();
      }}
      label={`Link a ${copy.requestName}`}
      placeholder={placeholder}
      segments={[{ sourceId: "items", ranking: "client", items }]}
      query={draft}
      onQueryChange={(next) => setDraft(sessionId, next)}
      createItem={(input) =>
        unavailableReason
          ? { error: unavailableReason }
          : withIcon(attachPullRequestFromInput(input, context), icon)
      }
      emptyMessage={emptyMessage}
      acceptLabel="Link"
      onAccept={handleAccept}
      summary={() => attachStatus}
    />
  );
}
