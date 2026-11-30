// The composer's live git and PR status, read where Pull Requests v2 reads its PRs when it's on.
// Each design's reads mount in their own component, so switching the flag swaps them whole.

import type { ReactNode } from "react";

import {
  type ComposerGitStatus,
  type ComposerGitStatusArgs,
  useComposerGitStatus,
} from "@/hooks/useComposerGitStatus";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { SHARED_SESSION_PULL_REQUEST_READS } from "@/newPullRequestPage/hooks/sharedSessionPullRequestReads";

interface ComposerGitStatusSourceProps extends ComposerGitStatusArgs {
  children: (status: ComposerGitStatus) => ReactNode;
}

export function ComposerGitStatusSource(props: ComposerGitStatusSourceProps) {
  // Each design's reads are their own component, so a flag change remounts them.
  return usePullRequestsV2() ? (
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
