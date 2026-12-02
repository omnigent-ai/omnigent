// Why linking a PR has to wait for the session's host, shared by the Pull Requests panel and
// ⌘K so a disconnected host turns both off with the same reason.

import { useSessionHostOffline } from "@/hooks/useAttachSessionPullRequest";
import { useSandboxResume } from "@/hooks/useSandboxResume";
import { useWorkspaceAsleep } from "@/hooks/useWorkspaceChangedFiles";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import type { usePullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";
import { storesSessionPullRequests } from "@/newPullRequestPage/hooks/useSessionPullRequests";

import { linkNeedsHostReason } from "../linkPullRequestAvailability";

/**
 * The reason linking needs the host back, or null while it can link. A server that stores PRs
 * verifies each link with the host's provider account, so an offline or sleeping host can't.
 */
export function useLinkNeedsHostReason(
  sessionId: string,
  info: Pick<ReturnType<typeof usePullRequestInfo>, "error">,
): string | null {
  const storesPrs = storesSessionPullRequests(useServerInfo());
  const hostOffline = useSessionHostOffline(sessionId, info);
  const sandboxAsleep = useWorkspaceAsleep(sessionId);
  const sandboxResuming = useSandboxResume(sessionId).status === "resuming";
  return storesPrs && hostOffline ? linkNeedsHostReason(sandboxAsleep, sandboxResuming) : null;
}
