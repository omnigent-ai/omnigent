import type {
  PullRequest,
  PullRequestCapabilities,
  PullRequestReviewCandidate,
} from "@/hooks/usePullRequests";
import type { MentionState } from "@/lib/composerMentions";

/** Where a PR comment editor finds the people it offers after `@`. */
export interface PullRequestMentionSource {
  conversationId: string;
  prUrl: string;
  /** Logins already on the PR: author, reviewers and commenters. */
  participants: string[];
  /** The provider lists the repository's collaborators and teams. */
  collaborators: boolean;
}

/** One person or team the `@` menu offers. */
export interface PullRequestMentionOption {
  /** Text inserted after `@`: a login, or `org/team` for a team. */
  handle: string;
  name: string | null;
  kind: "user" | "team";
  /** Already on the PR, so listed first. */
  participant: boolean;
}

export const MAX_PULL_REQUEST_MENTION_OPTIONS = 8;

/** Logins of the PR's author, requested reviewers and commenters, without duplicates. */
export function pullRequestParticipants(pr: PullRequest): string[] {
  const logins = [
    pr.author,
    ...(pr.reviewers ?? []).filter((reviewer) => reviewer.kind === "user").map((r) => r.login),
    ...(pr.comments ?? []).map((comment) => comment.author),
  ];
  const seen = new Set<string>();
  const participants: string[] = [];
  for (const login of logins) {
    if (!login || seen.has(login.toLowerCase())) continue;
    seen.add(login.toLowerCase());
    participants.push(login);
  }
  return participants;
}

/** The mention source for comment editors on `pr`. */
export function pullRequestMentionSource(
  conversationId: string,
  prUrl: string,
  pr: PullRequest,
  capabilities: PullRequestCapabilities,
): PullRequestMentionSource {
  return {
    conversationId,
    prUrl,
    participants: pullRequestParticipants(pr),
    // The reviewer picker's endpoint lists the collaborators and teams.
    collaborators: !!capabilities.reviewer_editing,
  };
}

/** The repository owner in a GitHub PR URL, which owns its teams; null when unparseable. */
export function pullRequestOwner(prUrl: string): string | null {
  try {
    return new URL(prUrl).pathname.split("/").filter(Boolean)[0] ?? null;
  } catch {
    return null;
  }
}

/**
 * The options matching `query`: participants first, then collaborators and teams,
 * each matched by a handle or team-slug prefix, or a display-name substring.
 */
export function pullRequestMentionOptions(
  query: string,
  participants: readonly string[],
  candidates: readonly PullRequestReviewCandidate[],
  owner: string | null,
): PullRequestMentionOption[] {
  const options: PullRequestMentionOption[] = participants.map((login) => ({
    handle: login,
    name: null,
    kind: "user",
    participant: true,
  }));
  for (const candidate of candidates) {
    if (candidate.kind === "team" && !owner) continue;
    options.push({
      handle: candidate.kind === "team" ? `${owner}/${candidate.login}` : candidate.login,
      name: candidate.name,
      kind: candidate.kind,
      participant: false,
    });
  }
  const needle = query.toLowerCase();
  const byHandle = new Map<string, PullRequestMentionOption>();
  for (const option of options) {
    const key = option.handle.toLowerCase();
    const existing = byHandle.get(key);
    if (existing) {
      existing.name ??= option.name;
      continue;
    }
    byHandle.set(key, option);
  }
  return [...byHandle.values()]
    .filter(
      (option) =>
        option.handle.toLowerCase().startsWith(needle) ||
        !!option.handle.split("/")[1]?.toLowerCase().startsWith(needle) ||
        !!option.name?.toLowerCase().includes(needle),
    )
    .slice(0, MAX_PULL_REQUEST_MENTION_OPTIONS);
}

/** Replace the typed mention with `@handle ` and return the new text and caret. */
export function insertPullRequestMention(
  text: string,
  mention: MentionState,
  handle: string,
): { text: string; caret: number } {
  const inserted = `@${handle} `;
  const after = text.slice(mention.end).replace(/^ /, "");
  return {
    text: text.slice(0, mention.start) + inserted + after,
    caret: mention.start + inserted.length,
  };
}
