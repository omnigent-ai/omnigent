// The composer's live git and PR status, read where the new PR page reads its PRs: with Pull
// Requests v2 on and a route whose host serves the page's reads, else the classic reads. Each
// set of reads mounts in its own component, so a change of flag or route swaps them whole.

import type { ReactNode } from "react";

import {
  type ComposerGitStatus,
  type ComposerGitStatusArgs,
  useComposerGitStatus,
} from "@/hooks/useComposerGitStatus";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { SHARED_SESSION_PULL_REQUEST_READS } from "@/newPullRequestPage/hooks/sharedSessionPullRequestReads";
import { usePullRequestPageRoute } from "@/pullRequestPage/pullRequestPageRoute";

interface ComposerGitStatusSourceProps extends ComposerGitStatusArgs {
  children: (status: ComposerGitStatus) => ReactNode;
}

export function ComposerGitStatusSource(props: ComposerGitStatusSourceProps) {
  return usePullRequestsV2() ? (
    <RoutedComposerGitStatus {...props} />
  ) : (
    <ClassicComposerGitStatus {...props} />
  );
}

/**
 * The shared reads where the session's route serves the new page, as the page decides it; the
 * classic reads on an older host, and while the route is still being asked.
 */
function RoutedComposerGitStatus(props: ComposerGitStatusSourceProps) {
  const route = usePullRequestPageRoute(props.sessionId ?? "");
  return route !== null && route !== "loading" ? (
    <SharedComposerGitStatus {...props} />
  ) : (
    <ClassicComposerGitStatus {...props} />
  );
}

function ClassicComposerGitStatus({ children, ...args }: ComposerGitStatusSourceProps) {
  return <>{children(useComposerGitStatus(args))}</>;
}

function SharedComposerGitStatus({ children, ...args }: ComposerGitStatusSourceProps) {
  return <>{children(useComposerGitStatus(args, SHARED_SESSION_PULL_REQUEST_READS))}</>;
}
