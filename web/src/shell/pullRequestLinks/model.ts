// A pull request link in chat, as the shared pull request actions see it: the PR
// it names, and whether it can be linked to the chat's session. Plain facts in,
// so the link's menu and ⌘K can't disagree.

import {
  type CodeHostPullRequest,
  parseCodeHostPullRequestUrl,
  isDeviceReadProvider,
} from "@/lib/codeHosts";
import { pullRequestKey } from "@/lib/pullRequestReference";
import type { KnownSessionPullRequests } from "@/lib/pullRequestReferences/sessionLookups";
import type { ReferenceLookup } from "@/lib/pullRequestReferences/useReferencedPullRequest";
import { SESSION_PULL_REQUEST_LIMIT_REASON } from "@/lib/sessionPullRequestMembership";
import {
  AVAILABLE,
  type CommandAvailability,
  isCommandAvailable,
  unavailableBecause,
} from "@/store/paletteCommands";

import type { PullRequestTarget } from "../pullRequestCommands/model";

/** What's known of a chat link's PR beyond its URL: the title and head branch its menu can copy. */
export interface KnownPullRequestDetails {
  title: string | null;
  headRef: string | null;
}

/**
 * A chat link's PR's title and branch, from what the session already has: the link's card read,
 * which holds the newest of its lookup and the session's own reads, then the session's PR info.
 */
export function knownPullRequestDetails(
  url: string,
  known: KnownSessionPullRequests,
  lookup: ReferenceLookup | undefined,
): KnownPullRequestDetails {
  const key = pullRequestKey(url);
  const selected =
    known.selected && pullRequestKey(known.selected.url) === key ? known.selected : null;
  const linked = known.linked.find((pr) => pullRequestKey(pr.url) === key);
  const read = lookup?.kind === "found" ? lookup.pr.title : null;
  return {
    title: read || selected?.title || linked?.title || null,
    headRef: selected?.head_ref || null,
  };
}

export const ALREADY_LINKED_REASON = "Already linked to this session.";
export const LINK_PENDING_REASON = "Wait for the pull request being linked.";

/** The PR a chat link names, on github.com, GitHub Enterprise or a device-read host; null for any other link. */
export function chatPullRequestTarget(
  href: string | null | undefined,
  /** The PR as the chat already recognized it, such as on a GitHub Enterprise host it knows. */
  known?: CodeHostPullRequest | null,
): PullRequestTarget | null {
  const pullRequest = known ?? parseCodeHostPullRequestUrl(href);
  if (!pullRequest) return null;
  return {
    url: pullRequest.url,
    number: pullRequest.number,
    // The link alone knows no title; ⌘K names it by number until something has read it.
    title: null,
    provider: isDeviceReadProvider(pullRequest.provider) ? pullRequest.provider : "github",
  };
}

export interface LinkToSessionFacts {
  /** Who may link PRs to the session: hidden without one, unavailable without edit access. */
  access: CommandAvailability;
  linked: boolean;
  /** The session links as many PRs as it can, so this one has no room. */
  full?: boolean;
  /** A link to the session is already in progress; links run one at a time. */
  pending: boolean;
  /** Why the session's host can't verify a link right now, or null while it can. */
  hostUnavailableReason: string | null;
}

/** Whether a PR can be linked to the session now, and why not, for every entry point. */
export function linkToSessionAvailability(facts: LinkToSessionFacts): CommandAvailability {
  if (!isCommandAvailable(facts.access)) return facts.access;
  if (facts.linked) return unavailableBecause(ALREADY_LINKED_REASON);
  if (facts.full) return unavailableBecause(SESSION_PULL_REQUEST_LIMIT_REASON);
  if (facts.pending) return unavailableBecause(LINK_PENDING_REASON);
  if (facts.hostUnavailableReason) {
    return unavailableBecause(facts.hostUnavailableReason);
  }
  return AVAILABLE;
}
