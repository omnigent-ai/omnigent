// What a pull request view shows for a PR no session of it can read: a plain sentence, a way to
// the session that linked it when one is known, and the PR on GitHub where its URL is. Never an error.

import { GitPullRequestIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { SourceSession } from "@/pullRequestList/subAgentPullRequests";
import { useOpenSessionPage } from "@/shell/OpenSessionPageContext";

export const SESSION_FREE_PULL_REQUEST_TITLE = "This pull request isn’t linked to a session here.";

/** What a session's view says of a PR only its sub-agent links. */
export function subAgentPullRequestTitle(subAgent: SourceSession): string {
  return `${subAgent.name} linked this pull request.`;
}

export function SessionFreePullRequestState({
  linkingSession,
  title = SESSION_FREE_PULL_REQUEST_TITLE,
  githubUrl,
}: {
  /** The session that linked the PR, when one is known. */
  linkingSession: SourceSession | null | undefined;
  /** What the view says of the PR; by default, that no session here links it. */
  title?: string;
  /** The PR on GitHub, offered beside the session where it's given. */
  githubUrl?: string;
}) {
  const openSessionPage = useOpenSessionPage();
  return (
    <div
      role="status"
      className="flex h-full flex-col items-center justify-center gap-2 p-6 text-center"
    >
      <GitPullRequestIcon aria-hidden className="size-8 text-muted-foreground/50" />
      <p className="text-ui text-foreground">{title}</p>
      {(linkingSession || githubUrl) && (
        <div className="flex flex-wrap items-center justify-center gap-1">
          {linkingSession && (
            <Button variant="link" size="sm" onClick={() => openSessionPage(linkingSession.id)}>
              Open {linkingSession.name}
            </Button>
          )}
          {githubUrl && (
            <Button asChild variant="link" size="sm">
              <a href={githubUrl} target="_blank" rel="noreferrer">
                Open on GitHub
              </a>
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
