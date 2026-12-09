// How the PR links in a pull request's own view open, with Pull Requests v2: its description's
// and comments' links and its `#N`. Where the view's sidebar shows PRs in tabs, a link opens there,
// in a tab already showing that PR when there is one.

import { useMemo } from "react";

import {
  pullRequestOpenIntentPreference,
  usePullRequestOpenPolicy,
} from "@/lib/pullRequestOpenDestination";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { useShowPullRequests, useShowsPullRequestTabs } from "@/shell/FileViewerContext";
import type { PullRequestReferenceLinkBehavior } from "@/shell/pullRequestReferences/PullRequestReferenceLink";

import { pullRequestLinkBehavior } from "./pullRequestLinkOpening";

/** Undefined without Pull Requests v2 or a session, which keeps the view's links as they were. */
export function usePullRequestPageLinkBehavior(
  conversationId: string | undefined,
): PullRequestReferenceLinkBehavior | undefined {
  const pullRequestsV2 = usePullRequestsV2();
  const showPullRequests = useShowPullRequests();
  const showsTabs = useShowsPullRequestTabs();
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  return useMemo(() => {
    if (!pullRequestsV2 || !conversationId) return undefined;
    return pullRequestLinkBehavior({
      conversationId,
      facts: { workspaceTab: showsTabs && showPullRequests !== null, intent, automatic },
      openInWorkspace: (url) => showPullRequests?.({ kind: "pull", url }, { classic: "stay" }),
    });
  }, [pullRequestsV2, conversationId, showPullRequests, showsTabs, intent, automatic]);
}
