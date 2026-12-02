// What linking a pull request to a session knows: the session's PRs and their host, the
// provider's wording, why linking can't happen now, and the suggestions and typed-link preview
// a picker shows. The Link a PR picker and the empty list's inline field read it; nothing here
// links.

import { type ReactNode, useMemo } from "react";

import type { QuickPickInputError, QuickPickItem } from "@/components/ui/quick-pick";
import type { Conversation } from "@/hooks/useConversations";
import { useSessionHostOffline } from "@/hooks/useAttachSessionPullRequest";
import { usePullRequestPreview } from "@/hooks/usePullRequestPreview";
import { usePullRequestSuggestions } from "@/hooks/usePullRequestSuggestions";
import { useSandboxResume } from "@/hooks/useSandboxResume";
import { useWorkspaceAsleep } from "@/hooks/useWorkspaceChangedFiles";
import { contextRepositories } from "@/lib/branchPullRequest";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useCodeHostContext } from "@/lib/codeHostContext";
import { codeHostProvider } from "@/lib/codeHosts";
import { pullRequestFastTrackAccount } from "@/lib/githubFastTrack";
import { gitProviderCopy, type GitProviderCopy } from "@/lib/gitProviders";
import { pullRequestKey } from "@/lib/pullRequestReference";
import {
  MAX_SESSION_PULL_REQUESTS,
  sessionPullRequestMembership,
} from "@/lib/sessionPullRequestMembership";
import { usePullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";
import {
  storesSessionPullRequests,
  useSessionPullRequests,
} from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { usePullRequestAttachStore } from "@/store/pullRequestAttach";
import { useSessionPullRequestIntentStore } from "@/store/sessionPullRequestIntents";

import {
  type AttachPullRequestContext,
  attachPullRequestFromInput,
  workspaceRemoteEvidence,
} from "../attachPullRequestItems";
import { linkNeedsHostReason } from "../linkPullRequestAvailability";

export interface AttachPullRequestContextOptions {
  /** Whether the picker shows; a closed one reads no remotes, suggestions or preview. */
  open: boolean;
  /** What's typed, previewed when it's a link the host can look up. */
  draft: string;
  /** Sessions a suggestion may name as already linking a PR. */
  conversations?: readonly Conversation[];
  /** Offer GitHub's suggestions; on by default. */
  suggestions?: boolean;
  /** Look up a typed link's PR before linking it, to show it; on by default. */
  preview?: boolean;
}

export interface AttachPullRequestContextResult {
  context: AttachPullRequestContext;
  copy: GitProviderCopy;
  /** The provider's icon, for the picker's items. */
  icon: ReactNode;
  /** Why linking can't happen now, such as an offline host; null while it can. */
  unavailableReason: string | null;
  preview: ReturnType<typeof usePullRequestPreview>;
  suggestions: ReturnType<typeof usePullRequestSuggestions>;
  /** The PR typed input names, why it can't be linked, or null while there's nothing yet. */
  resolveInput: (input: string) => QuickPickItem<string> | QuickPickInputError | null;
}

function withIcon<Result>(result: Result, icon: ReactNode): Result {
  return result && typeof result === "object" && "id" in result ? { ...result, icon } : result;
}

export function useAttachPullRequestContext(
  sessionId: string,
  {
    open,
    draft,
    conversations,
    suggestions: offerSuggestions = true,
    preview: offerPreview = true,
  }: AttachPullRequestContextOptions,
): AttachPullRequestContextResult {
  const attempt = usePullRequestAttachStore((state) => state.attempts[sessionId]);

  const info = usePullRequestInfo(sessionId, { poll: false });
  // The checkout's remotes, read on this Mac, resolve a typed number without the host.
  const stored = useSessionPullRequests(sessionId, info.data);
  const storesPrs = storesSessionPullRequests(useServerInfo());
  const hostOffline = useSessionHostOffline(sessionId, info);
  const sandboxAsleep = useWorkspaceAsleep(sessionId);
  const sandboxResuming = useSandboxResume(sessionId).status === "resuming";

  const storedPrs = stored.data?.prs;
  const livePrs = info.data?.prs;
  // No payload yet means no provider is known; a stored PR can name it.
  const provider = info.data ? info.data.provider : (storedPrs?.[0]?.provider ?? null);
  const copy = gitProviderCopy(
    provider,
    undefined,
    info.data?.provider_display ?? storedPrs?.[0]?.provider_display,
  );

  // The selected account's host is authoritative; otherwise every signed-in host.
  const accounts = info.data?.auth?.accounts ?? info.data?.accounts;
  const selectedLogin = info.data?.auth?.selected_account ?? info.data?.selected_account;
  const selectedHost = accounts?.find((account) => account.login === selectedLogin)?.host;
  const repository = info.data?.repo?.name_with_owner ?? storedPrs?.[0]?.repository ?? null;
  // The workspace's own remote names the repository's host where the host's payload doesn't.
  const codeHost = useCodeHostContext(sessionId, { enabled: open });
  const workspaceRemote = useMemo(
    () =>
      workspaceRemoteEvidence({ data: codeHost.data, isFetching: codeHost.isFetching }, repository),
    [codeHost.data, codeHost.isFetching, repository],
  );

  // Hosts that can't link PRs, or that are offline, explain why instead of failing on submit.
  const unavailableReason =
    storesPrs && hostOffline
      ? linkNeedsHostReason(sandboxAsleep, sandboxResuming)
      : info.data?.tracking_available === false
        ? `This session’s host can’t link ${copy.requestName}s. Update the host to link one.`
        : null;

  // GitHub suggests PRs as the host's account; elsewhere the picker takes a pasted link.
  const fastTrackAccount = useMemo(
    () =>
      pullRequestFastTrackAccount({
        provider,
        prHost: selectedHost,
        selectedAccount: selectedLogin,
      }),
    [provider, selectedHost, selectedLogin],
  );
  const suggestions = usePullRequestSuggestions(
    fastTrackAccount,
    repository,
    offerSuggestions && open && unavailableReason === null,
  );
  const loadedSuggestions = suggestions.status === "ready" ? suggestions.suggestions : null;
  // A typed link the host looks up shows the PR before linking.
  const preview = usePullRequestPreview(draft, open && offerPreview, sessionId);
  const previewed = preview.status === "ready" ? preview.preview : null;

  const intents = useSessionPullRequestIntentStore((store) => store.bySession[sessionId]);
  // The PR being linked from here says "Linking…", not that it's already linked.
  const linkingKey =
    attempt?.status === "pending" && attempt.url ? pullRequestKey(attempt.url) : null;
  const linkedKeys = useMemo(() => {
    const { [linkingKey ?? ""]: _linking, ...others } = intents ?? {};
    return sessionPullRequestMembership({ stored: stored.data, live: livePrs, intents: others })
      .keys;
  }, [stored.data, livePrs, intents, linkingKey]);
  const context = useMemo<AttachPullRequestContext>(() => {
    const sessionPullRequests = [...(livePrs ?? []), ...(storedPrs ?? [])];
    return {
      sessionId,
      provider,
      repository,
      numberPrefix: copy.prNumberPrefix,
      requestName: copy.requestName,
      // The same membership every surface uses; a PR inferred from the branch isn't in it.
      linkedUrls: [...linkedKeys],
      full: linkedKeys.size >= MAX_SESSION_PULL_REQUESTS,
      sessionPullRequests,
      accountHosts: selectedHost
        ? [selectedHost]
        : (accounts ?? []).flatMap((account) => (account.host ? [account.host] : [])),
      workspaceRemote,
      contextRepositories: contextRepositories(codeHost.data, (host) => codeHostProvider(host)),
      branchPullRequest: info.data?.pr ?? null,
      conversations,
      suggestions: loadedSuggestions,
      preview: previewed,
    };
  }, [
    sessionId,
    provider,
    repository,
    info.data,
    accounts,
    selectedHost,
    workspaceRemote,
    livePrs,
    storedPrs,
    linkedKeys,
    copy,
    conversations,
    loadedSuggestions,
    codeHost.data,
    previewed,
  ]);

  const ProviderIcon = copy.Icon;
  const icon = useMemo(() => <ProviderIcon className="size-4" aria-hidden />, [ProviderIcon]);
  const resolveInput = (input: string): QuickPickItem<string> | QuickPickInputError | null =>
    unavailableReason
      ? { error: unavailableReason }
      : withIcon(attachPullRequestFromInput(input, context), icon);
  return { context, copy, icon, unavailableReason, preview, suggestions, resolveInput };
}
