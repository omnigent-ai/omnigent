// Linking one pull request to a session, as the Link a PR picker does: through the session's
// host, one attempt per session at a time, then a toast and the PR shown.

import { useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";

import { showToast } from "@/components/ui/toast";
import { useAttachSessionPullRequest } from "@/hooks/useAttachSessionPullRequest";
import { attachPullRequest } from "@/store/pullRequestAttach";

import { pullRequestShortLabel } from "../attachPullRequestItems";
import { showLinkedPullRequest } from "./showLinkedPullRequest";

/**
 * Link a PR's URL to `sessionId`; its progress and failure land in the attach store's attempt.
 * Resolves with the linked URL, or null when it didn't link.
 */
export function useLinkSessionPullRequest(
  sessionId: string,
  numberPrefix: string,
): (url: string) => Promise<string | null> {
  const { mutateAsync } = useAttachSessionPullRequest(sessionId);
  const queryClient = useQueryClient();
  return useCallback(
    async (url: string) => {
      const linkedUrl = await attachPullRequest(sessionId, url, mutateAsync);
      if (!linkedUrl) return null;
      showToast(`Linked ${pullRequestShortLabel(linkedUrl, numberPrefix)}`);
      // The tabs sidebar shows it in its own tab; Classic's panel already selects it.
      showLinkedPullRequest(queryClient, sessionId, linkedUrl, "stay");
      return linkedUrl;
    },
    [sessionId, mutateAsync, numberPrefix, queryClient],
  );
}
