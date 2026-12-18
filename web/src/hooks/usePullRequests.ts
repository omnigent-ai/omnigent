import { createComment, type Comment } from "./useComments";
import { githubReadBudgetEnabled } from "@/lib/capabilities";
import { pacedPollInterval } from "@/lib/pullRequestPolling";
import {
  pullRequestRefreshPreference,
  selectedPullRequestPollMs,
} from "@/lib/pullRequestRefreshPreference";
import { requestLocalReviewContext } from "@/lib/localReviewContext";
import { createStoredChoicePreference } from "@/lib/storedChoicePreference";
import { useServerInfo } from "@/lib/CapabilitiesContext";
// Serves every git provider. Runtime names (query keys, routes, test ids) keep
// the `github` prefix because they are stable wire ids.
//
// TanStack Query hooks for session PR resources and local associations.
//
//   usePullRequestInfo           — GET /resources/github
//                                  repo / branch / base ref / associated PR + CI summary.
//   usePullRequestChangedFiles   — GET /resources/github/changes
//                                  the PR's changed files (sidebar list).
//   usePullRequestDiff           — GET /resources/github/diff
//                                  the whole PR as one unified-diff patch.
//   fetchPullRequestFileContents — GET /resources/github/diff/{path}?base=<ref>
//                                  before/after full content for one file, fetched on
//                                  demand to expand unchanged context (not a hook).
//   usePullRequestRepoLabels     — GET /resources/github/labels
//                                  the labels the selected PR's repository offers.
//   useUpdatePullRequestLabels   — POST /resources/github/labels
//                                  add / remove labels on the selected PR.
//   usePullRequestMergeOptions   — GET /resources/github/merge-options
//                                  the merge methods the selected PR's repository allows.
//   useMergePullRequest          — POST /resources/github/merge
//                                  merge the selected PR at the head the panel showed.
//   useDisablePullRequestAutoMerge — POST /resources/github/disable-auto-merge
//                                  turn off the selected PR's auto-merge.
//   usePullRequestReviewCandidates — GET /resources/github/reviewers
//                                  the users and teams a review can be requested from.
//   useUpdatePullRequestReviewers — POST /resources/github/reviewers
//                                  request reviews / withdraw pending requests.
//   useUpdatePullRequestDetails  — POST /resources/github/details
//                                  replace the selected PR's title and/or description.
//   uploadPullRequestAttachment  — POST /resources/github/attachments
//                                  upload an image or video to embed in the description.
//
// Runner-offline (503 runner_unavailable) and no-os_env (404) are handled the
// same way as the workspace filesystem hooks — reusing their helpers.

import {
  type Query,
  queryOptions,
  skipToken,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect, useReducer, useSyncExternalStore } from "react";
import {
  appendReviewReply,
  type ReviewComment,
  type ReviewThreadsPage,
  type ReviewThread,
  type ReviewThreadAnchor,
} from "@/lib/pullRequestReviewThreads";
import type { GitProviderDisplay } from "@/lib/gitProviders";
import { authenticatedFetch } from "@/lib/identity";
import {
  ASSOCIATION_REPLY,
  isAssociationReply,
  withListedPullRequests,
} from "@/lib/sessionPullRequestReply";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  isRunnerUnavailable503,
  RunnerOfflineError,
  runnerOfflineRetryDelay,
  useRunnerOfflineRetry,
  useSessionActive,
  useTrailingInvalidate,
  useWorkspaceServeable,
  type WorkspaceChangedFile,
} from "@/hooks/useWorkspaceChangedFiles";

/** One CI check the PR ran, bucketed for the checks summary. */
export interface PullRequestCheckRun {
  name: string;
  bucket: "passing" | "failing" | "pending" | "cancelled" | "skipped";
  /** Link to the run on the provider or external CI, or null when unknown. */
  url: string | null;
}

export interface PullRequestChecks {
  passing: number;
  failing: number;
  pending: number;
  /** Absent on older hosts. */
  cancelled?: number;
  skipped?: number;
  total: number;
  /** Per-check details (job names) for the hover breakdown. */
  runs: PullRequestCheckRun[];
  /** Some checks could not be read; counts cover only the returned results. */
  partial?: boolean;
}

/** One top-level PR conversation comment (from `gh pr view --json comments`).
 *  Minimized/collapsed comments are dropped by the runner, matching GitHub. */
export interface PullRequestComment {
  /** Commenter's GitHub login, or null when unknown. */
  author: string | null;
  /** The author's stable id, for providers whose display names aren't unique.
   *  Null when the provider has none. */
  author_id?: string | null;
  /** Comment body (GitHub-flavored markdown). */
  body: string;
  /** ISO-8601 creation time, or null. */
  created_at: string | null;
  /** Link to the comment on GitHub, or null. */
  url: string | null;
}

export interface PullRequestTimelineEvent {
  id: string;
  kind: "commit" | "force_push";
  author: string | null;
  /** Commit time for commits; event time for force pushes. */
  created_at: string | null;
  url: string | null;
  sha: string | null;
  previous_sha?: string | null;
  message?: string | null;
}

export type PullRequestReviewerState =
  "PENDING" | "APPROVED" | "COMMENTED" | "CHANGES_REQUESTED" | "DISMISSED";

export interface PullRequestReviewer {
  login: string;
  kind: "user" | "team";
  state: PullRequestReviewerState;
}

/** A label on a PR or in its repository. */
export interface PullRequestLabel {
  name: string;
  /** Six lowercase hex digits without `#`, or null when the provider sent none. */
  color: string | null;
  description: string | null;
}

/** A project the PR is in, with its Status field's value when the project has one. */
export interface PullRequestProject {
  title: string;
  status: string | null;
}

/** The PR's milestone. */
export interface PullRequestMilestone {
  title: string;
  /** ISO 8601 due date, or null when the milestone has none. */
  due_on: string | null;
  url: string | null;
}

/** A `gh pr merge` method. */
export type PullRequestMergeMethod = "merge" | "squash" | "rebase";

/** Auto-merge enabled on a PR; the method is GitHub's upper-case name, e.g. "SQUASH". */
export interface PullRequestAutoMerge {
  merge_method: string | null;
  enabled_by: string | null;
  enabled_at: string | null;
}

export interface PullRequest {
  number: number;
  title: string;
  /** "OPEN" | "MERGED" | "CLOSED" (as reported by gh). */
  state: string;
  url: string;
  is_draft: boolean;
  author: string | null;
  /** The author's stable id, for providers whose display names aren't unique.
   *  Null when the provider has none. */
  author_id?: string | null;
  base_ref: string | null;
  head_ref: string | null;
  checks: PullRequestChecks;
  /** False when the signed-in token cannot read check runs (GitHub refuses them to
   *  fine-grained personal access tokens), so `checks` is empty. Absent means supported. */
  checks_supported?: boolean;
  head_sha?: string;
  base_sha?: string;
  /** HTTPS web URL of the source (possibly fork) repository; null when unknown or deleted. */
  head_repository_url?: string | null;
  /** PR description (GitHub-flavored markdown); null when empty. Optional: a
   *  host predating the Summary tab omits it, so treat undefined as none. */
  body?: string | null;
  /** Top-level PR comments GitHub shows by default; absent from an older host. */
  comments?: PullRequestComment[];
  comments_partial?: boolean;
  /** Commit and force-push activity; absent from older hosts and other providers. */
  timeline_events?: PullRequestTimelineEvent[];
  timeline_partial?: boolean;
  /** Assigned reviewers and their current review state; absent from older hosts. */
  reviewers?: PullRequestReviewer[];
  /** The PR's labels; absent from older hosts and providers that don't report them. */
  labels?: PullRequestLabel[];
  /** The projects the PR is in; absent from older hosts and providers that don't report them. */
  projects?: PullRequestProject[];
  /** Null when the PR has no milestone; absent when the host can't report it. */
  milestone?: PullRequestMilestone | null;
  /** GitHub's `mergeStateStatus`, e.g. "CLEAN" or "BLOCKED"; null when unreported.
   *  Absent from older hosts and providers that don't report it. */
  merge_state_status?: string | null;
  /** Null when auto-merge is off; absent when the host can't report it. */
  auto_merge?: PullRequestAutoMerge | null;
}

export interface PullRequestRepo {
  name_with_owner: string | null;
  /** Host of the repo's forge instance, e.g. "github.com"; absent from older hosts and
   *  providers that don't report it. */
  host?: string;
}

/** A `gh`-configured account — one option in the panel's account selector. */
export interface PullRequestAccount {
  login: string;
  /** Whether this is gh's currently-active account for the host. */
  active: boolean;
  /** gh's per-account validation state, e.g. "success" (null on old gh). */
  state: string | null;
  host: string | null;
}

/** Sign-in state for the workspace's git provider. */
export interface PullRequestAuth {
  authenticated: boolean;
  /** Sign-in guidance from the host, or null to use the provider's own. */
  hint: string | null;
  /** The provider CLI the host runs (`gh`, `az`), or null when it needs none. */
  cli: { name: string; available: boolean } | null;
  /** Accounts the account selector offers, or null when the provider has none. */
  accounts: PullRequestAccount[] | null;
  /** The account the host uses for this workspace. */
  selected_account: string | null;
}

/** Optional panel features the provider supports. */
export interface PullRequestCapabilities {
  account_switching: boolean;
  base_remote_selection: boolean;
  line_counts: boolean;
  linked_pr_diff: boolean;
  /** The PR's labels can be added and removed; absent from older hosts. */
  label_editing?: boolean;
  /** The PR can be merged from the panel; absent from older hosts. */
  merging?: boolean;
  /** Top-level comments can be posted; absent from older hosts. */
  comment_posting?: boolean;
  review_threads?: boolean;
  review_thread_replies?: boolean;
  review_thread_creation?: boolean;
  /** Reviews can be requested and pending requests withdrawn; absent from older hosts. */
  reviewer_editing?: boolean;
  /** The PR's title and description can be edited; absent from older hosts. */
  details_editing?: boolean;
  /** A merge runs as the account the dialog sends; absent from older hosts. */
  merge_as_account?: boolean;
  /** Images and videos can be uploaded into the description; absent from older hosts. */
  attachment_uploads?: boolean;
  /** The PR's commits can be listed and read one at a time; absent from older hosts. */
  commit_history?: boolean;
}

/** Why the panel can't show pull request content.
 *  - `not_a_git_repo` — the workspace exists but isn't a git checkout.
 *  - `no_os_env` — no workspace/filesystem to read (404 from a current host).
 *  - `unsupported_remote` — no supported provider serves the workspace's
 *    remote (see `remote_host`).
 *  - `host_outdated` — the host predates the `/resources/github` route and
 *    404s "Resource 'github' not found"; synthesized in {@link fetchPullRequestInfo}.
 *  - `no_remote` — with `available: true`, a checkout with no git remote, so there's
 *    no repository to look up. */
export type PullRequestUnavailableReason =
  | "not_a_git_repo"
  | "no_os_env"
  | "unsupported_remote"
  | "provider_unavailable"
  | "host_outdated"
  | "no_remote";

export interface PullRequestAssociation {
  url: string;
  host: string;
  repository: string;
  number: number;
  title?: string | null;
  relationship: "created" | "worked_on" | "attached" | "inferred";
  /** Git provider id; absent from hosts that predate providers (GitHub). */
  provider?: string;
  provider_display?: GitProviderDisplay;
  /** "OPEN" | "MERGED" | "CLOSED" as the host last fetched it; null until it does. */
  state?: string | null;
  /** Whether the PR was a draft at that fetch. */
  is_draft?: boolean;
  /** Epoch seconds of that fetch, or null. */
  state_checked_at?: number | null;
}

function prQuery(prUrl?: string): string {
  return prUrl ? `?${new URLSearchParams({ pr_url: prUrl })}` : "";
}

export interface PullRequestInfo {
  object: "session.github.info";
  prs?: PullRequestAssociation[];
  selected_pr_url?: string;
  tracking_available?: boolean;
  /** `"association"` on a link or unlink answer that lists only the session's PRs. */
  reply?: typeof ASSOCIATION_REPLY;
  /** False only when this isn't a git repo (see reason); the diff needs one. */
  available: boolean;
  /** Why unavailable — see {@link PullRequestUnavailableReason}. */
  reason?: PullRequestUnavailableReason;
  /** The remote's host, sent with reason `unsupported_remote`. */
  remote_host?: string;
  /** Git provider id ("github", ...). `null` means no provider is
   *  known; absent means a host that predates the field, which serves GitHub. */
  provider?: string | null;
  provider_display?: GitProviderDisplay | null;
  warnings?: string[];
  /** Failures on other remotes do not change the selected provider’s state. */
  discovery_warnings?: string[];
  auth?: PullRequestAuth;
  capabilities?: PullRequestCapabilities;
  /** True when the reader isn't the session's owner, so it can't change the PR here. */
  owner_only_changes?: boolean;
  /** Whether the `gh` CLI is present on the host.
   *  @deprecated Legacy GitHub field; read `auth.cli`. Removal in 0.19.0. */
  gh_available?: boolean;
  /** Whether gh has an authenticated host.
   *  @deprecated Legacy GitHub field; read `auth.authenticated`. Removal in 0.19.0. */
  authenticated?: boolean;
  branch?: string;
  /** The selected PR's repo when one is tracked, else the workspace's. */
  repo?: PullRequestRepo | null;
  /** The workspace checkout's own repo, whatever PR is selected; absent from older hosts,
   *  explicit PR reads, and checkouts whose preferred remote isn't recognized. */
  workspace_repo?: PullRequestRepo;
  /** The PR's base branch; null when there's no PR (the tab is a PR view). */
  base_ref?: string | null;
  pr?: PullRequest | null;
  /** Configured gh accounts.
   *  @deprecated Legacy GitHub field; read `auth.accounts`. Removal in 0.19.0. */
  accounts?: PullRequestAccount[];
  /** The login gh runs as for this workspace.
   *  @deprecated Legacy GitHub field; read `auth.selected_account`. Removal in 0.19.0. */
  selected_account?: string | null;
}

/** Info with the provider fields filled in by {@link normalizePullRequestInfo}. */
export interface NormalizedPullRequestInfo extends PullRequestInfo {
  provider: string | null;
  auth: PullRequestAuth;
  capabilities: PullRequestCapabilities;
}

/** GitHub's feature set, assumed for hosts that predate `capabilities`. */
const GITHUB_CAPABILITIES: PullRequestCapabilities = {
  account_switching: true,
  base_remote_selection: true,
  line_counts: true,
  linked_pr_diff: true,
};

/**
 * Fill `provider`, `auth`, and `capabilities` for a host that predates them
 * and sends only the legacy GitHub fields, which stay on the result. An absent
 * `provider` becomes GitHub; an explicit `null` stays `null`.
 * Idempotent, so readers can apply it to data of either shape.
 */
export function normalizePullRequestInfo(raw: PullRequestInfo): NormalizedPullRequestInfo {
  return {
    ...raw,
    // Older hosts can leave a removed branch PR selected despite an empty registry.
    ...(raw.tracking_available &&
    raw.prs &&
    raw.selected_pr_url &&
    !raw.prs.some((pr) => pr.url === raw.selected_pr_url)
      ? { selected_pr_url: undefined }
      : {}),
    provider: raw.provider === undefined ? "github" : raw.provider,
    auth: raw.auth ?? legacyPullRequestAuth(raw),
    capabilities: raw.capabilities ?? GITHUB_CAPABILITIES,
  };
}

/** @deprecated Maps the legacy GitHub fields; remove with them in 0.19.0. */
function legacyPullRequestAuth(raw: PullRequestInfo): PullRequestAuth {
  return {
    // Only an explicit false means signed out; older payloads may omit it. No
    // `gh` means no session, whatever `authenticated` says.
    authenticated: raw.authenticated !== false && raw.gh_available !== false,
    hint: null,
    cli: raw.gh_available === undefined ? null : { name: "gh", available: raw.gh_available },
    accounts: raw.accounts ?? null,
    selected_account: raw.selected_account ?? null,
  };
}

/** A file changed on the branch relative to its base. Same shape as the
 *  workspace changed-files list, plus a "renamed" status. */
export type PullRequestChangedFile = Omit<WorkspaceChangedFile, "status"> & {
  status: WorkspaceChangedFile["status"] | "renamed";
  /** The old path of a renamed file. */
  previous_path?: string | null;
};

export interface PullRequestChangedFilesResult {
  available: boolean;
  data: PullRequestChangedFile[];
  /** True when the provider truncated the list. */
  has_more?: boolean;
  warning?: string;
  /** The provider's total changed-file count, when known. */
  total_count?: number | null;
  /** The revision the list describes, when pinned. */
  head_sha?: string | null;
  base_sha?: string | null;
}

export interface PullRequestFileDiffResponse {
  object: "session.github.file_diff";
  path: string;
  /** Content at the base merge-base, or null for an added file. */
  before: string | null;
  /** Content at HEAD, or null for a deleted file. */
  after: string | null;
}

class PullRequestApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/** Surface the server's error message (e.g. a git failure) rather than a bare
 *  status code, mirroring the workspace hooks. */
export async function errorFromResponse(res: Response): Promise<Error> {
  let message = `${res.status} ${res.statusText}`;
  try {
    const body = (await res.json()) as { error?: { message?: string }; detail?: unknown };
    if (body?.error?.message) message = body.error.message;
    else if (typeof body?.detail === "string" && body.detail) message = body.detail;
  } catch {
    // Non-JSON body (gateway/front-door error) — keep the status line.
  }
  return new PullRequestApiError(message, res.status);
}

/** Classify a 404 body from the GitHub resource endpoint.
 *
 * A host/runner predating the `/resources/github` route has no such resource,
 * so its generic resource lookup 404s "Resource 'github' not found". That
 * distinct message is the only signal that the host is too old (an old host
 * can't advertise a version field the new UI would know to read), so we match
 * it to steer the panel to its "update your host" state rather than the
 * generic "unavailable" one. Every other 404 (no workspace, missing dir) is a
 * genuine `no_os_env`.
 *
 * Temporary: the route ships in 0.13.0, so this shim is only for hosts below
 * it. @deprecated — expected removal ~0.16.0, once <0.13.0 hosts have aged out.
 */
export function pullRequestNotFoundReason(
  message: string | undefined,
): PullRequestUnavailableReason {
  return message && /resource\b.*\bgithub\b.*not found/i.test(message)
    ? "host_outdated"
    : "no_os_env";
}

export async function fetchPullRequestInfo(
  conversationId: string,
  prUrl?: string,
  signal?: AbortSignal,
  allowCached = false,
): Promise<PullRequestInfo> {
  const params = new URLSearchParams(prUrl ? { pr_url: prUrl } : {});
  if (allowCached) params.set("allow_cached", "true");
  const search = params.toString();
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github${search ? `?${search}` : ""}`,
    { signal },
  );
  if (res.status === 404) {
    // Preserve the server's message so an outdated host (no github route) is
    // told to update, rather than collapsing every 404 to "unavailable".
    let message: string | undefined;
    try {
      const body = (await res.json()) as { error?: { message?: string } };
      message = body?.error?.message;
    } catch {
      // Non-JSON body — fall back to the generic reason.
    }
    return normalizePullRequestInfo({
      object: "session.github.info",
      available: false,
      reason: pullRequestNotFoundReason(message),
      // The host answered without naming a provider, so none is assumed.
      provider: null,
    });
  }
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw await errorFromResponse(res);
  return normalizePullRequestInfo((await res.json()) as PullRequestInfo);
}

/** Poll cadence while the panel is open and the GitHub state can still change.
 *  Covers both the setup/availability states the user resolves outside the app
 *  (install `gh`, `gh auth login`/`switch`, `cd` into a repo) — cheap local
 *  git/gh checks — and the waiting-for-a-PR / CI-running states, which cost a
 *  `gh` API call but only while the panel is actually focused. */
const PULL_REQUEST_POLL_MS = 5_000;
const PULL_REQUEST_LIST_POLL_MS = 30_000;

/**
 * Whether a fetch of `query` is an interval poll, which may take the runner's
 * previous read: the answer is at most one read old, and the next poll corrects it.
 *
 * Mount, focus and reopen refetches run only once data is stale, and Refresh, turn
 * end and edits invalidate first, so a fetch of valid data that is still fresh for
 * an active polling observer is that observer's timer. Polls slower than the stale
 * time, such as list rows, read the forge every time. A user refresh must invalidate
 * too ({@link useRefreshPullRequestInfo}); a plain `refetch()` would count as a poll.
 */
export function pollAcceptsCachedAnswer(
  query: Query<PullRequestInfo> | undefined,
  now = Date.now(),
): boolean {
  if (!query || query.state.data === undefined || query.state.isInvalidated) return false;
  const age = now - query.state.dataUpdatedAt;
  return query.observers.some(({ options }) => {
    const interval =
      typeof options.refetchInterval === "function"
        ? options.refetchInterval(query)
        : options.refetchInterval;
    return (
      options.enabled !== false &&
      typeof interval === "number" &&
      interval > 0 &&
      typeof options.staleTime === "number" &&
      age < options.staleTime
    );
  });
}

/**
 * The panel's poll interval for the current GitHub info, or `false` to stop.
 *
 * While the panel is open we keep polling in every state that can still change
 * from something the user does outside the app — the setup/availability states
 * (no repo, not signed in, repo unresolved) as well as waiting for a PR and
 * watching an open PR's checks. It rests (returns `false`) only at a stable end
 * state: an open PR whose checks have all settled, or a merged/closed PR. A
 * resting panel still refreshes on the turn-end invalidate (see
 * {@link usePullRequestInfo}); resting only forgoes the interval poll. Kept pure
 * and exported so each state is unit-testable.
 *
 * A provider can authenticate with a token without installing its CLI, so
 * a missing CLI counts only while signed out.
 *
 * Note: an open PR on a repo with no CI stays at `total === 0` and so keeps
 * polling while the panel is open+focused — we can't tell "no CI" from "checks
 * haven't registered yet", and freshness wins for the cost of a focused poll.
 */
export function computePullRequestPollInterval(
  info: PullRequestInfo | undefined,
  listRow = false,
): number | false {
  // List rows refresh less often and rest once closed; explicit Refresh still refetches them.
  if (listRow) return info?.pr && info.pr.state !== "OPEN" ? false : PULL_REQUEST_LIST_POLL_MS;
  // No usable info yet — an initial error, or a transient fetch failure with no
  // cached data. Keep trying; runner-offline is gated off by `enabled`.
  if (!info) return PULL_REQUEST_POLL_MS;
  // The mutations below seed the cache with raw payloads, so normalize here.
  const { auth } = normalizePullRequestInfo(info);
  // Setup / availability states, all resolved outside the app.
  if (!info.available || !auth.authenticated || !info.repo?.name_with_owner) {
    return PULL_REQUEST_POLL_MS;
  }
  const pr = info.pr;
  if (!pr) return PULL_REQUEST_POLL_MS; // set up, waiting for a PR to appear
  if (info.warnings?.length || pr.checks.partial || pr.comments_partial)
    return PULL_REQUEST_POLL_MS;
  if (pr.state !== "OPEN") return false; // merged/closed → nothing left to watch
  // Open PR: poll while checks run or haven't registered; stop once settled.
  return pr.checks.pending > 0 || pr.checks.total === 0 ? PULL_REQUEST_POLL_MS : false;
}

/**
 * The panel's poll. A session whose PRs the server tracks polls at the open PR's
 * selected cadence; a merged or closed PR rests, even while its details are
 * partial, since each poll is a full PR read.
 */
export function computePanelPullRequestPollInterval(
  info: PullRequestInfo | undefined,
): number | false {
  if (!info?.tracking_available) return computePullRequestPollInterval(info);
  if (info.pr && info.pr.state !== "OPEN") return false;
  return selectedPullRequestPollMs();
}

/** Poll linked PRs until all known states are terminal; unknown states keep refreshing. */
export function computeLinkedPullRequestPollInterval(
  info: Pick<PullRequestInfo, "pr" | "prs"> | undefined,
): number | false {
  const selected = info?.pr;
  const associations = info?.prs?.filter((pr) => pr.url !== selected?.url) ?? [];
  const summaries = selected ? [...associations, selected] : associations;
  return summaries.some((pr) => !["MERGED", "CLOSED"].includes(pr.state?.toUpperCase() ?? ""))
    ? PULL_REQUEST_LIST_POLL_MS
    : false;
}

function usePullRequestQueryContext(rawConversationId: string | undefined) {
  // A `temp:*` id (navigate-first new-chat window) has no server session.
  const conversationId = isTempConvId(rawConversationId) ? undefined : rawConversationId;
  const serveable = useWorkspaceServeable(conversationId);
  // Use the health poll so hovering sidebar rows does not load their session snapshots.
  const retry = useRunnerOfflineRetry(serveable !== false);
  return { conversationId, enabled: !!conversationId && serveable !== false, retry };
}

/** The query key of a session's pull request info, or one of its pull requests' by URL. */
export function pullRequestInfoQueryKey(conversationId: string | undefined, prUrl?: string) {
  return ["github-info", conversationId, ...(prUrl ? [prUrl] : [])];
}

/** Background reads of individual pull requests in flight at once, across every session. */
const PULL_REQUEST_READ_CONCURRENCY = 2;

interface QueuedPullRequestRead {
  key: string;
  start: () => void;
}

/**
 * Runs reads of individual pull requests a few at a time, oldest first.
 *
 * The composer and the panel's list poll one read per linked PR, and each read
 * asks the host's git provider. Unqueued, a session that links dozens of PRs
 * keeps enough requests open to use up the browser's concurrent requests to
 * the server, so sends and streams in every session wait behind them. Queued,
 * those statuses fill in gradually.
 *
 * A prioritized PR, the one open in a details view, goes first and may use one
 * more slot, so it doesn't wait behind background reads. That slot is shared:
 * a read the user has moved away from keeps it until it settles, so moving
 * between PRs faster than they load can't add more requests.
 */
class PullRequestReadQueue {
  private running = 0;
  private readonly waiting: QueuedPullRequestRead[] = [];
  private readonly prioritized = new Map<string, number>();

  async run<T>(key: string, signal: AbortSignal, read: () => Promise<T>): Promise<T> {
    signal.throwIfAborted();
    const release = await this.waitForTurn(key, signal);
    try {
      // Closing a session frees its running reads' slots before it cancels the waiting ones,
      // so a read can be handed a slot just as it's cancelled; it must not start then.
      signal.throwIfAborted();
      return await read();
    } finally {
      release();
    }
  }

  /** Reads `key` ahead of the queue until the returned function is called. */
  prioritize(key: string): () => void {
    this.prioritized.set(key, (this.prioritized.get(key) ?? 0) + 1);
    this.drain();
    return () => {
      const remaining = (this.prioritized.get(key) ?? 1) - 1;
      if (remaining > 0) this.prioritized.set(key, remaining);
      else this.prioritized.delete(key);
    };
  }

  /** Resolves, once `key` may start, with a function that frees its slot. */
  private waitForTurn(key: string, signal: AbortSignal): Promise<() => void> {
    return new Promise((resolve, reject) => {
      const entry: QueuedPullRequestRead = {
        key,
        start: () => {
          signal.removeEventListener("abort", abandon);
          this.running += 1;
          let holding = true;
          const release = () => {
            if (!holding) return;
            holding = false;
            signal.removeEventListener("abort", release);
            this.running -= 1;
            this.drain();
          };
          // A read that outlives its cancelled query must not keep its slot.
          signal.addEventListener("abort", release, { once: true });
          resolve(release);
        },
      };
      // A cancelled query, such as one whose session closed, gives up its place.
      const abandon = () => {
        this.waiting.splice(this.waiting.indexOf(entry), 1);
        reject(signal.reason);
      };
      signal.addEventListener("abort", abandon, { once: true });
      this.waiting.push(entry);
      this.drain();
    });
  }

  private drain() {
    for (;;) {
      const viewed = this.waiting.findIndex((entry) => this.prioritized.has(entry.key));
      if (viewed >= 0 && this.running < PULL_REQUEST_READ_CONCURRENCY + 1) {
        this.waiting.splice(viewed, 1)[0]!.start();
      } else if (this.waiting.length > 0 && this.running < PULL_REQUEST_READ_CONCURRENCY) {
        this.waiting.shift()!.start();
      } else {
        return;
      }
    }
  }
}

const pullRequestReads = new PullRequestReadQueue();

function pullRequestReadKey(conversationId: string, prUrl: string): string {
  return JSON.stringify([conversationId, prUrl]);
}

/**
 * Reads `prUrl` ahead of the session's other PRs while the caller shows it, so the
 * request the user opened never waits behind background status reads.
 */
export function usePullRequestReadPriority(
  rawConversationId: string | undefined,
  prUrl: string | undefined,
): void {
  const conversationId = isTempConvId(rawConversationId) ? undefined : rawConversationId;
  useEffect(() => {
    if (!conversationId || !prUrl) return undefined;
    return pullRequestReads.prioritize(pullRequestReadKey(conversationId, prUrl));
  }, [conversationId, prUrl]);
}

function pullRequestInfoQueryOptions(
  { conversationId, enabled, retry }: ReturnType<typeof usePullRequestQueryContext>,
  options?: { poll?: boolean | "list" | "linked"; prUrl?: string },
) {
  const prUrl = options?.prUrl;
  return queryOptions({
    queryKey: pullRequestInfoQueryKey(conversationId, prUrl),
    queryFn: ({ client, queryKey, signal }) => {
      const query = client.getQueryCache().find<PullRequestInfo>({ queryKey, exact: true });
      const allowCached = pollAcceptsCachedAnswer(query);
      return prUrl
        ? pullRequestReads.run(pullRequestReadKey(conversationId!, prUrl), signal, () =>
            fetchPullRequestInfo(conversationId!, prUrl, signal, allowCached),
          )
        : fetchPullRequestInfo(conversationId!, undefined, undefined, allowCached);
    },
    enabled,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    staleTime: 30_000,
    gcTime: 30 * 60_000,
    refetchInterval: options?.poll
      ? (query) => {
          const info = query.state.data;
          if (options.poll === "linked") return computeLinkedPullRequestPollInterval(info);
          const budget = githubReadBudgetEnabled();
          const tracking = options.poll === true && info?.tracking_available === true;
          const interval =
            options.poll === "list"
              ? computePullRequestPollInterval(info, true)
              : computePanelPullRequestPollInterval(info);
          // With the read budget on, the panel's polls pause in an unfocused window, and the
          // open PR's tracking read slows in an idle one, as on the new page. A stopped
          // poll stays stopped: the pacer's retry of an unanswered read isn't pacing.
          return budget && interval !== false
            ? pacedPollInterval(query, interval, null, { idlePaced: tracking })
            : interval;
        }
      : false,
    refetchIntervalInBackground: false,
  });
}

/**
 * Fetch GitHub context (repo, branch, base ref, PR + CI summary) for a session.
 *
 * Disabled when the runner is known offline. Retries the runner-offline case
 * with capped backoff so a cold-booting runner resolves before any error UI.
 *
 * Refetch follows the session lifecycle and the caller's polling mode:
 *   - Turn end: a trailing invalidate on the focused session's active→idle
 *     transition, so a PR the agent opened during the turn shows up (in the
 *     status-line indicator and the panel) without a manual refresh. This is
 *     the always-on path — the status line uses it even with the tab closed.
 *   - Panel poll: pass `{ poll: true }` (the GitHub panel does) to also poll
 *     while the panel is open — see {@link computePullRequestPollInterval} for which
 *     states poll and which rest. It catches changes a turn boundary can't
 *     (setup fixed outside the app, CI progressing after the turn). Backgrounded
 *     tabs pause (`refetchIntervalInBackground: false`).
 *   - Composer: `{ poll: "linked" }` uses the list cadence for open or unknown
 *     PR states. Empty and terminal lists rest until a turn end or explicit refresh.
 */
export function usePullRequestInfo(
  rawConversationId: string | undefined,
  options?: { poll?: boolean | "list" | "linked"; prUrl?: string },
) {
  const context = usePullRequestQueryContext(rawConversationId);
  // Prefix invalidation also refreshes usePullRequestInfos queries for this session.
  useTrailingInvalidate(
    context.conversationId,
    useSessionActive(context.conversationId),
    "github-info",
  );
  // A change of the refresh choice re-renders, so the next poll takes its interval at once.
  pullRequestRefreshPreference.use();
  return useQuery(pullRequestInfoQueryOptions(context, options));
}

/**
 * Reads the shared GitHub-info entry without refetching on mount or focus. An empty
 * entry still loads, with the context's retries; a failed one waits for another
 * reader such as {@link usePullRequestInfo} or an invalidation.
 */
export function usePullRequestInfoSnapshot(rawConversationId: string | undefined) {
  const context = usePullRequestQueryContext(rawConversationId);
  return useQuery({
    ...pullRequestInfoQueryOptions(context),
    refetchOnMount: false,
    // Otherwise every newly mounted reader refetches a failed query.
    retryOnMount: false,
    refetchOnWindowFocus: false,
  });
}

/**
 * Read a session's PR info again from GitHub, as the panel's Refresh does. The
 * queries are invalidated first, so none of these reads takes the runner's previous answer.
 */
export function useRefreshPullRequestInfo(rawConversationId: string | undefined) {
  const queryClient = useQueryClient();
  const conversationId = isTempConvId(rawConversationId) ? undefined : rawConversationId;
  return useCallback(
    () =>
      conversationId
        ? queryClient.invalidateQueries({ queryKey: pullRequestInfoQueryKey(conversationId) })
        : Promise.resolve(),
    [queryClient, conversationId],
  );
}

/** Linked PR details, by default at the list cadence; the session's base query handles turn-end refresh. */
export function usePullRequestInfos(
  rawConversationId: string | undefined,
  prUrls: string[],
  options?: { poll?: "list" | false },
) {
  const context = usePullRequestQueryContext(rawConversationId);
  const poll = options?.poll ?? "list";
  return useQueries({
    queries: prUrls.map((prUrl) => pullRequestInfoQueryOptions(context, { poll, prUrl })),
  });
}

/** The account (a gh login) and/or base repo (a git remote name or `owner/repo`)
 *  to pin for this session's workspace. Either may be omitted to leave it as-is;
 *  an empty `account` clears the per-repo preference. */
export interface PullRequestPreferenceInput {
  pr_url?: string;
  account?: string;
  remote?: string;
}

async function postPullRequestPreference(
  conversationId: string,
  body: PullRequestPreferenceInput,
): Promise<PullRequestInfo> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/preferences`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw await errorFromResponse(res);
  return (await res.json()) as PullRequestInfo;
}

/**
 * Save the account / base-repo selection through the runner or host fallback,
 * update the info cache, and invalidate the selected PR's files, diff, and
 * merge options (which name the account's last-used method).
 */
export function useSetPullRequestPreference(conversationId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: PullRequestPreferenceInput) =>
      postPullRequestPreference(conversationId!, body),
    onSuccess: (info, body) => {
      // A `pr_url` reply describes that PR, so it belongs in that PR's query.
      queryClient.setQueryData(
        ["github-info", conversationId, ...(body.pr_url ? [body.pr_url] : [])],
        info,
      );
    },
    // The host may have saved the account before the reply failed, so the cached
    // one is no longer known to be right; nothing shows it until the refetch does.
    onError: (_error, body) => {
      if (body.account === undefined) return;
      queryClient.setQueriesData<PullRequestInfo>(
        { queryKey: ["github-info", conversationId] },
        (info) =>
          info && (!body.pr_url || info.selected_pr_url === body.pr_url)
            ? withoutSelectedAccount(info)
            : info,
      );
    },
    // The host may save the choice and still fail the reply, so refetch either way.
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ["github-info", conversationId] });
      queryClient.invalidateQueries({ queryKey: ["github-changed-files", conversationId] });
      queryClient.invalidateQueries({ queryKey: ["github-pr-diff", conversationId] });
      queryClient.invalidateQueries({ queryKey: ["github-merge-options", conversationId] });
    },
  });
}

function withoutSelectedAccount(info: PullRequestInfo): PullRequestInfo {
  return {
    ...info,
    ...(info.selected_account !== undefined ? { selected_account: null } : {}),
    ...(info.auth ? { auth: { ...info.auth, selected_account: null } } : {}),
  };
}

/** `pr_url` plus the `base:head` revision the diff and file list are pinned to. */
function pinnedPrQuery(prUrl?: string, revision?: string): string {
  const query = new URLSearchParams(prUrl ? { pr_url: prUrl } : {});
  const [baseSha, headSha] = revision?.split(":") ?? [];
  if (prUrl && baseSha && headSha) {
    query.set("base_sha", baseSha);
    query.set("head_sha", headSha);
  }
  return query.size ? `?${query}` : "";
}

async function fetchPullRequestChangedFiles(
  conversationId: string,
  prUrl?: string,
  revision?: string,
): Promise<PullRequestChangedFilesResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/changes${pinnedPrQuery(prUrl, revision)}`,
  );
  if (res.status === 404) return { available: false, data: [] };
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw await errorFromResponse(res);
  const json = (await res.json()) as Omit<PullRequestChangedFilesResult, "available">;
  return { ...json, available: true };
}

/**
 * Fetch the PR's changed files (the "Files changed" list). Enabled only when a
 * PR exists (pass `hasPr` from {@link usePullRequestInfo}); the runner returns an
 * empty list otherwise.
 */
export function usePullRequestChangedFiles(
  conversationId: string | undefined,
  hasPr: boolean,
  prUrl?: string,
  revision?: string,
) {
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(serveable !== false);
  return useQuery({
    queryKey: ["github-changed-files", conversationId, ...(prUrl ? [prUrl, revision] : [])],
    queryFn: () => fetchPullRequestChangedFiles(conversationId!, prUrl, revision),
    // Only a PR has files to show — skip the call in every no-PR / unavailable
    // / unauthenticated state (the panel shows an empty state instead).
    enabled: !!conversationId && hasPr && serveable !== false,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    staleTime: 30_000,
    gcTime: 30 * 60_000,
  });
}

/**
 * Fetch before/after full content for one changed file — used on demand to
 * expand unchanged context in the diff view (the `loadDiffFiles` loader), not
 * as a hook. Returns `""` sides normalized by the caller.
 */
export async function fetchPullRequestFileContents(
  conversationId: string,
  path: string,
  base: string | undefined,
  selected?: { pr_url: string; previous_path?: string; head_sha?: string; base_sha?: string },
): Promise<PullRequestFileDiffResponse> {
  // Encode each path segment individually so slashes remain structural.
  const encodedPath = path.split("/").map(encodeURIComponent).join("/");
  const query = new URLSearchParams();
  if (base) query.set("base", base);
  for (const [key, value] of Object.entries(selected ?? {})) {
    if (value) query.set(key, value);
  }
  const params = query.size ? `?${query}` : "";
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}` +
      `/resources/github/diff/${encodedPath}${params}`,
  );
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw await errorFromResponse(res);
  return (await res.json()) as PullRequestFileDiffResponse;
}

export interface PullRequestDiffResponse {
  object: "session.github.pr_diff";
  /** Available text diffs as one unified patch; listed files without a patch
   *  get a per-file fallback in the panel. */
  patch: string;
  head_sha?: string;
  base_sha?: string;
  /** Why the host can't diff this PR, e.g. `pr_outside_workspace`. */
  unavailable_reason?: string;
  message?: string;
}

/** GET one patch resource of the session's GitHub panel: the whole PR, or one commit. */
async function fetchPullRequestPatch(
  conversationId: string,
  resource: "diff" | "commit-diff" | "compare-diff",
  query: string,
): Promise<PullRequestDiffResponse> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/${resource}${query}`,
  );
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw await errorFromResponse(res);
  return (await res.json()) as PullRequestDiffResponse;
}

async function fetchPullRequestDiff(
  conversationId: string,
  prUrl?: string,
  revision?: string,
): Promise<PullRequestDiffResponse> {
  return fetchPullRequestPatch(conversationId, "diff", pinnedPrQuery(prUrl, revision));
}

/**
 * Fetch the whole PR as one unified diff patch. The panel parses it
 * client-side into per-file diffs, so the entire PR renders from a single
 * call. Enabled only when a PR exists (pass `hasPr` from {@link usePullRequestInfo});
 * disabled when the runner is known offline.
 */
export function usePullRequestDiff(
  conversationId: string | undefined,
  hasPr: boolean,
  prUrl?: string,
  revision?: string,
) {
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(serveable !== false);
  return useQuery({
    queryKey: ["github-pr-diff", conversationId, ...(prUrl ? [prUrl, revision] : [])],
    queryFn: () => fetchPullRequestDiff(conversationId!, prUrl, revision),
    enabled: !!conversationId && hasPr && serveable !== false,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    staleTime: 30_000,
    gcTime: 30 * 60_000,
  });
}

/** One commit of the pull request, as the Commits view lists it. */
export interface PullRequestCommit {
  object: "session.github.commit";
  sha: string;
  /** The first line of the commit message. */
  title: string;
  author: string | null;
  /** The git author date, ISO 8601. */
  date: string | null;
  /** Other pull requests whose head is this commit, such as a stacked PR's parent. */
  head_of?: { number: number; url: string | null; state: string | null }[];
}

/** The most commits the server lists for one pull request (GitHub's own limit). */
export const PULL_REQUEST_COMMITS_LIMIT = 250;

/**
 * The server or runner predates the commit routes. A 404 is the only answer they give to a commit
 * read; every other failure is a 400, 502 or 503 and keeps its own error.
 */
export class PullRequestCommitsUnsupportedError extends Error {
  constructor() {
    super(
      "This Omnigent server doesn't support pull request commits. Update it to browse commits.",
    );
  }
}

// PRs whose server lacks the commit routes, kept for the page's life so the switch stays hidden.
const commitsUnsupportedPrs = new Set<string>();
const commitsUnsupportedListeners = new Set<() => void>();

function commitsKey(conversationId: string, prUrl: string | undefined): string {
  return JSON.stringify([conversationId, prUrl ?? ""]);
}

/** Classifies a failed commit read: a 404 marks the PR unsupported, and any other error passes through. */
function commitReadError(error: unknown, conversationId: string, prUrl: string): unknown {
  if (!(error instanceof PullRequestApiError) || error.status !== 404) return error;
  commitsUnsupportedPrs.add(commitsKey(conversationId, prUrl));
  for (const listener of commitsUnsupportedListeners) listener();
  return new PullRequestCommitsUnsupportedError();
}

/** Whether this PR's server lacks the commit routes, so its Commits view is unavailable. */
export function usePullRequestCommitsUnsupported(
  conversationId: string | undefined,
  prUrl: string | undefined,
): boolean {
  return useSyncExternalStore(
    (listener) => {
      commitsUnsupportedListeners.add(listener);
      return () => {
        commitsUnsupportedListeners.delete(listener);
      };
    },
    () => commitsUnsupportedPrs.has(commitsKey(conversationId ?? "", prUrl)),
  );
}

export interface PullRequestCommitsResult {
  object: "list";
  /** Oldest first; at most {@link PULL_REQUEST_COMMITS_LIMIT}, with `has_more` when the PR has more. */
  data: PullRequestCommit[];
  has_more: boolean;
}

async function fetchPullRequestCommits(
  conversationId: string,
  prUrl: string,
  headSha: string,
): Promise<PullRequestCommitsResult> {
  const query = new URLSearchParams({ pr_url: prUrl, head_sha: headSha });
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/commits?${query}`,
  );
  if (res.status === 503 && (await isRunnerUnavailable503(res))) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw commitReadError(await errorFromResponse(res), conversationId, prUrl);
  return (await res.json()) as PullRequestCommitsResult;
}

/**
 * The PR's commit list, pinned to the head the Changes list shows. Enabled only
 * once that head is known, so the list and the file list describe one revision.
 */
export function usePullRequestCommits(
  conversationId: string | undefined,
  prUrl: string | undefined,
  headSha: string | null,
  enabled: boolean,
) {
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(serveable !== false);
  return useQuery({
    queryKey: ["github-pr-commits", conversationId, prUrl, headSha],
    queryFn: () => fetchPullRequestCommits(conversationId!, prUrl!, headSha!),
    enabled: enabled && !!conversationId && !!prUrl && !!headSha && serveable !== false,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    staleTime: 30_000,
    gcTime: 30 * 60_000,
  });
}

async function fetchPullRequestCommitDiff(
  conversationId: string,
  prUrl: string,
  commitSha: string,
): Promise<PullRequestDiffResponse> {
  const query = new URLSearchParams({ pr_url: prUrl, commit_sha: commitSha });
  return fetchPullRequestPatch(conversationId, "commit-diff", `?${query}`).catch(
    (error: unknown) => {
      throw commitReadError(error, conversationId, prUrl);
    },
  );
}

async function fetchPullRequestChangesSince(
  conversationId: string,
  prUrl: string,
  commitSha: string,
  headSha: string,
): Promise<PullRequestDiffResponse> {
  const query = new URLSearchParams({ pr_url: prUrl, head_sha: headSha, from_sha: commitSha });
  return fetchPullRequestPatch(conversationId, "compare-diff", `?${query}`).catch(
    (error: unknown) => {
      // A peer without the route still serves single commits, so only this view is unavailable.
      if (error instanceof PullRequestApiError && error.status === 404) {
        throw new Error(
          "Showing changes since a commit needs an updated Omnigent server and host.",
        );
      }
      throw error;
    },
  );
}

/**
 * One commit's patch, read by its full id, or with `untilHeadSha` the PR's changes after
 * that commit up to that head. Enabled only while a commit is picked. Both ends are fixed
 * commits, so the patch never changes and stays fresh for the whole cache lifetime.
 */
export function usePullRequestCommitDiff(
  conversationId: string | undefined,
  prUrl: string | undefined,
  commitSha: string | null,
  untilHeadSha: string | null = null,
) {
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(serveable !== false);
  return useQuery({
    queryKey: ["github-pr-commit-diff", conversationId, prUrl, commitSha, untilHeadSha],
    queryFn: () =>
      untilHeadSha
        ? fetchPullRequestChangesSince(conversationId!, prUrl!, commitSha!, untilHeadSha)
        : fetchPullRequestCommitDiff(conversationId!, prUrl!, commitSha!),
    enabled: !!conversationId && !!prUrl && !!commitSha && serveable !== false,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    // Only a response that carries the patch is final; an unavailable one is retried like any other.
    staleTime: (query) =>
      query.state.data && !query.state.data.unavailable_reason ? Infinity : 30_000,
    gcTime: 30 * 60_000,
  });
}

/** Link or unlink a PR through the runner or host; returns the refreshed info. */
export async function updateSessionPr(
  conversationId: string,
  body: { url: string; action: "attach" | "remove" },
): Promise<PullRequestInfo> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/prs`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, reply: ASSOCIATION_REPLY }),
    },
  );
  if (!response.ok) throw await errorFromResponse(response);
  return normalizePullRequestInfo((await response.json()) as PullRequestInfo);
}

export function useUpdateSessionPr(conversationId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    // Per session, so a link still running after a session switch updates only its own.
    mutationKey: ["update-session-pr", conversationId],
    mutationFn: (body: { url: string; action: "attach" | "remove" }) =>
      updateSessionPr(conversationId, body),
    onSuccess: async (info, body) => {
      const infoKey = ["github-info", conversationId];
      const keepsRemovedEntry = (query: Query) =>
        body.action !== "remove" || query.queryKey[2] !== body.url;
      // Reads the cancel below interrupts; a short answer redoes only these.
      const interrupted = new Set(
        queryClient
          .getQueryCache()
          .findAll({ queryKey: infoKey, fetchStatus: "fetching" })
          .map((query) => query.queryHash),
      );
      await queryClient.cancelQueries({ queryKey: infoKey });
      if (isAssociationReply(info) && info.prs) {
        // Only the list changed, so no PR's details are read again; a new PR's own query reads
        // its details, and the removed PR's entry stays until the panel switches selection.
        const prs = info.prs;
        for (const query of queryClient
          .getQueryCache()
          .findAll({ queryKey: infoKey, predicate: keepsRemovedEntry })) {
          const previous = query.state.data as PullRequestInfo | undefined;
          if (!previous) continue;
          // The details are as old as before; a newer stored state must still win over them.
          queryClient.setQueryData(query.queryKey, withListedPullRequests(previous, prs), {
            updatedAt: query.state.dataUpdatedAt,
          });
        }
        if (interrupted.size > 0) {
          void queryClient.invalidateQueries({
            queryKey: infoKey,
            predicate: (query) => interrupted.has(query.queryHash) && keepsRemovedEntry(query),
          });
        }
        return;
      }
      if (!isAssociationReply(info)) writeFullUpdateReply(queryClient, conversationId, info, body);
      void queryClient.invalidateQueries({ queryKey: infoKey, predicate: keepsRemovedEntry });
    },
  });
}

/** Cache a full answer from an older server or host, which read the panel again itself. */
function writeFullUpdateReply(
  queryClient: QueryClient,
  conversationId: string,
  info: PullRequestInfo,
  body: { url: string; action: "attach" | "remove" },
) {
  // An attach reply reads only that PR; attaching doesn't change the workspace's repo.
  const workspaceRepo = queryClient.getQueryData<PullRequestInfo>([
    "github-info",
    conversationId,
  ])?.workspace_repo;
  queryClient.setQueryData(
    ["github-info", conversationId],
    info.workspace_repo || !workspaceRepo ? info : { ...info, workspace_repo: workspaceRepo },
  );
  if (info.selected_pr_url) {
    queryClient.setQueryData(["github-info", conversationId, info.selected_pr_url], info);
  }
  if (body.action === "remove") {
    // Keep the observer's key populated until the panel switches selection.
    queryClient.setQueryData(["github-info", conversationId, body.url], info);
  }
}

export interface PullRequestRepoLabels {
  object: "list";
  /** Sorted by name. */
  data: PullRequestLabel[];
  /** The repository has more labels than the host lists. */
  has_more: boolean;
}

/** GET or POST one of the selected PR's editable resources, e.g. `labels`. */
async function fetchPullRequestEditResource<T>(
  conversationId: string,
  resource:
    | "labels"
    | "reviewers"
    | "comments"
    | `review-threads/${string}/replies`
    | "review-threads"
    | "details"
    | "attachments"
    | "merge-options"
    | "merge"
    | "merge-as"
    | "disable-auto-merge",
  request: { prUrl: string } | { body: unknown } | { form: FormData },
): Promise<T> {
  const path = `/v1/sessions/${encodeURIComponent(conversationId)}/resources/github/${resource}`;
  const response =
    "prUrl" in request
      ? await authenticatedFetch(`${path}${prQuery(request.prUrl)}`)
      : await authenticatedFetch(
          path,
          "form" in request
            ? { method: "POST", body: request.form }
            : {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(request.body),
              },
        );
  if (response.status === 503 && (await isRunnerUnavailable503(response))) {
    throw new RunnerOfflineError();
  }
  if (!response.ok) throw await errorFromResponse(response);
  return (await response.json()) as T;
}

/** The labels the selected PR's repository offers, for the label picker. */
export function usePullRequestRepoLabels(conversationId: string, prUrl: string, enabled: boolean) {
  return useQuery({
    queryKey: ["github-labels", conversationId, prUrl],
    queryFn: () =>
      fetchPullRequestEditResource<PullRequestRepoLabels>(conversationId, "labels", { prUrl }),
    enabled,
    retry: false,
    // A repository's label set rarely changes while the picker is in use.
    staleTime: 5 * 60_000,
  });
}

/** One label edit; the full labels let the panel show the change before it lands. */
export interface PullRequestLabelChange {
  prUrl: string;
  add: PullRequestLabel[];
  remove: PullRequestLabel[];
}

/** Mutation key of {@link useUpdatePullRequestLabels}, for reading pending edits. */
export function pullRequestLabelsMutationKey(conversationId: string) {
  return ["github-labels-update", conversationId] as const;
}

/** Apply a label edit to a PR's labels. GitHub label names are case-insensitive. */
export function applyPullRequestLabelChange(
  labels: readonly PullRequestLabel[],
  change: Pick<PullRequestLabelChange, "add" | "remove">,
): PullRequestLabel[] {
  const key = (label: PullRequestLabel) => label.name.toLowerCase();
  const dropped = new Set([...change.add, ...change.remove].map(key));
  return [...labels.filter((label) => !dropped.has(key(label))), ...change.add];
}

/**
 * Add and remove labels on the selected PR through the runner or host fallback.
 * Edits run one at a time; pending and queued ones are read with
 * {@link pullRequestLabelsMutationKey}. A success writes the PR's resulting
 * labels into the info cache, and a failure refetches it.
 */
export function useUpdatePullRequestLabels(conversationId: string) {
  const queryClient = useQueryClient();
  const infoKey = ["github-info", conversationId];
  return useMutation({
    mutationKey: pullRequestLabelsMutationKey(conversationId),
    // One edit at a time, in click order, so GitHub and the cache end in the last state shown.
    scope: { id: `github-labels-${conversationId}` },
    mutationFn: (change: PullRequestLabelChange) =>
      fetchPullRequestEditResource<{ labels: PullRequestLabel[] }>(conversationId, "labels", {
        body: {
          pr_url: change.prUrl,
          add: change.add.map((label) => label.name),
          remove: change.remove.map((label) => label.name),
        },
      }),
    onSuccess: async ({ labels }, change) => {
      // A poll that started before the edit landed would bring the old labels back.
      await queryClient.cancelQueries({ queryKey: infoKey });
      queryClient.setQueriesData<NormalizedPullRequestInfo>({ queryKey: infoKey }, (info) =>
        info?.pr && info.selected_pr_url === change.prUrl
          ? { ...info, pr: { ...info.pr, labels } }
          : info,
      );
    },
    onError: () => queryClient.invalidateQueries({ queryKey: infoKey }),
  });
}

export interface PullRequestMergeOptions {
  object: "session.github.merge_options";
  /** The methods the repository allows, in display order. */
  methods: PullRequestMergeMethod[];
  /** The method to preselect; null when the repository allows none. */
  default: PullRequestMergeMethod | null;
}

/** The merge methods the selected PR's repository allows, for the Merge button and dialog. */
export function usePullRequestMergeOptions(
  conversationId: string,
  prUrl: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: ["github-merge-options", conversationId, prUrl],
    queryFn: () =>
      fetchPullRequestEditResource<PullRequestMergeOptions>(conversationId, "merge-options", {
        prUrl,
      }),
    enabled,
    retry: false,
    // A repository's merge settings rarely change while the panel is open.
    staleTime: 5 * 60_000,
  });
}

interface PullRequestMergeResult {
  object: "session.github.pr_merge";
  pr_url: string;
}

export interface PullRequestMergeRequest {
  prUrl: string;
  mergeMethod: PullRequestMergeMethod;
  /** The head commit the panel showed; GitHub refuses the merge if the branch moved. */
  expectedHead: string;
  /** The account the dialog showed. The merge runs as it, through a route that a
   *  server or host unable to bind it refuses, and it becomes the PR's account. */
  account?: string;
}

const MERGE_AS_UNSUPPORTED =
  "This Omnigent server or host can’t merge as a chosen account. Update them, or merge on GitHub.";

/** An older server or runner has no merge-as route; an older host has no such op. */
function mergeAsUnsupported(error: unknown): boolean {
  if (!(error instanceof PullRequestApiError)) return false;
  return (
    (error.status === 404 && error.message === "Not Found") ||
    error.message.startsWith("unknown fs write op")
  );
}

/**
 * Merge the selected PR through the runner or host fallback. A merge can't be
 * undone, so nothing shows it as merged until the refetched info says so.
 */
export function useMergePullRequest(conversationId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ["github-merge", conversationId],
    scope: { id: `github-merge-${conversationId}` },
    mutationFn: async (request: PullRequestMergeRequest) => {
      const body = {
        pr_url: request.prUrl,
        merge_method: request.mergeMethod,
        expected_head: request.expectedHead,
      };
      if (request.account === undefined) {
        return fetchPullRequestEditResource<PullRequestMergeResult>(conversationId, "merge", {
          body,
        });
      }
      // Never retried as a plain merge: that would run as whichever account is saved.
      return fetchPullRequestEditResource<PullRequestMergeResult>(conversationId, "merge-as", {
        body: { ...body, account: request.account },
      }).catch((error: unknown) => {
        throw mergeAsUnsupported(error) ? new Error(MERGE_AS_UNSUPPORTED) : error;
      });
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["github-info", conversationId] }),
  });
}

/** Turn off the selected PR's auto-merge; the refetched info shows the result. */
export function useDisablePullRequestAutoMerge(conversationId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: ["github-disable-auto-merge", conversationId],
    mutationFn: (prUrl: string) =>
      fetchPullRequestEditResource<PullRequestMergeResult>(conversationId, "disable-auto-merge", {
        body: { pr_url: prUrl },
      }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["github-info", conversationId] }),
  });
}

/** A user or team a review can be requested from. */
export interface PullRequestReviewCandidate {
  /** A user's login or a team's slug. */
  login: string;
  kind: "user" | "team";
  /** Display name, or null when the provider has none. */
  name: string | null;
}

export interface PullRequestReviewCandidates {
  object: "list";
  /** Users, then teams, each sorted by login. */
  data: PullRequestReviewCandidate[];
  /** The repository has more candidates than the host lists. */
  has_more: boolean;
}

/** The users and teams a review of the selected PR can be requested from. */
export function usePullRequestReviewCandidates(
  conversationId: string,
  prUrl: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: ["github-reviewers", conversationId, prUrl],
    queryFn: () =>
      fetchPullRequestEditResource<PullRequestReviewCandidates>(conversationId, "reviewers", {
        prUrl,
      }),
    enabled,
    retry: false,
    // Repository collaborators rarely change while the picker is in use.
    staleTime: 5 * 60_000,
  });
}

/** Who a review is requested from or withdrawn for. */
export type PullRequestReviewerTarget = Pick<PullRequestReviewer, "login" | "kind">;

/** One reviewer edit: request reviews from `add`, withdraw the requests of `remove`. */
export interface PullRequestReviewerChange {
  prUrl: string;
  add: PullRequestReviewerTarget[];
  remove: PullRequestReviewerTarget[];
}

/** Mutation key of {@link useUpdatePullRequestReviewers}, for reading pending edits. */
export function pullRequestReviewersMutationKey(conversationId: string) {
  return ["github-reviewers-update", conversationId] as const;
}

/** Identity of a reviewer; GitHub logins and team slugs are case-insensitive. */
export function pullRequestReviewerKey(reviewer: PullRequestReviewerTarget): string {
  return `${reviewer.kind}:${reviewer.login.toLowerCase()}`;
}

/** Apply a reviewer edit as the provider will: requested reviewers become pending. */
export function applyPullRequestReviewerChange(
  reviewers: readonly PullRequestReviewer[],
  change: Pick<PullRequestReviewerChange, "add" | "remove">,
): PullRequestReviewer[] {
  const removed = new Set(change.remove.map(pullRequestReviewerKey));
  const added = new Map(change.add.map((target) => [pullRequestReviewerKey(target), target]));
  const kept = reviewers
    .filter((reviewer) => !removed.has(pullRequestReviewerKey(reviewer)))
    .map((reviewer) =>
      added.has(pullRequestReviewerKey(reviewer))
        ? { ...reviewer, state: "PENDING" as const }
        : reviewer,
    );
  const present = new Set(kept.map(pullRequestReviewerKey));
  const appended = [...added]
    .filter(([key]) => !present.has(key))
    .map(([, target]) => ({ ...target, state: "PENDING" as const }));
  return [...kept, ...appended];
}

/**
 * Request and withdraw reviews on the selected PR through the runner or host
 * fallback. Like {@link useUpdatePullRequestLabels}, edits run one at a time; a
 * success writes the PR's resulting reviewers into the info cache, and a failure
 * refetches it.
 */
export function useUpdatePullRequestReviewers(conversationId: string) {
  const queryClient = useQueryClient();
  const infoKey = ["github-info", conversationId];
  return useMutation({
    mutationKey: pullRequestReviewersMutationKey(conversationId),
    scope: { id: `github-reviewers-${conversationId}` },
    mutationFn: (change: PullRequestReviewerChange) =>
      fetchPullRequestEditResource<{ reviewers: PullRequestReviewer[] }>(
        conversationId,
        "reviewers",
        {
          body: {
            pr_url: change.prUrl,
            add: change.add.map(({ login, kind }) => ({ login, kind })),
            remove: change.remove.map(({ login, kind }) => ({ login, kind })),
          },
        },
      ),
    onSuccess: async ({ reviewers }, change) => {
      // A poll that started before the edit landed would bring the old reviewers back.
      await queryClient.cancelQueries({ queryKey: infoKey });
      queryClient.setQueriesData<NormalizedPullRequestInfo>({ queryKey: infoKey }, (info) =>
        info?.pr && info.selected_pr_url === change.prUrl
          ? { ...info, pr: { ...info.pr, reviewers } }
          : info,
      );
    },
    onError: () => queryClient.invalidateQueries({ queryKey: infoKey }),
  });
}

/** A title and/or description edit; an omitted field keeps its current value. */
export interface PullRequestDetailsChange {
  prUrl: string;
  title?: string;
  body?: string;
}

interface PullRequestDetails {
  object: "session.github.pr_details";
  title: string;
  body: string;
}

/**
 * Replace the selected PR's title and/or description through the runner or host
 * fallback. A success writes GitHub's resulting title and body into the info cache.
 */
export function useUpdatePullRequestDetails(conversationId: string) {
  const queryClient = useQueryClient();
  const infoKey = ["github-info", conversationId];
  return useMutation({
    mutationKey: ["github-details-update", conversationId],
    scope: { id: `github-details-${conversationId}` },
    mutationFn: (change: PullRequestDetailsChange) =>
      fetchPullRequestEditResource<PullRequestDetails>(conversationId, "details", {
        body: { pr_url: change.prUrl, title: change.title, body: change.body },
      }),
    onSuccess: async ({ title, body }, change) => {
      // A poll that started before the edit landed would bring the old text back.
      await queryClient.cancelQueries({ queryKey: infoKey });
      queryClient.setQueriesData<NormalizedPullRequestInfo>({ queryKey: infoKey }, (info) =>
        info?.pr && info.selected_pr_url === change.prUrl
          ? { ...info, pr: { ...info.pr, title, body } }
          : info,
      );
    },
  });
}

/** An uploaded description attachment. */
export interface PullRequestAttachment {
  object: "session.github.pr_attachment";
  /** The URL to embed in the description. */
  url: string;
  /** The file name the provider stored, with an extension matching its type. */
  name: string;
  content_type: string;
}

/** Upload an image or video for the selected PR's description; the PR itself is unchanged. */
export function uploadPullRequestAttachment(
  conversationId: string,
  prUrl: string,
  file: File,
): Promise<PullRequestAttachment> {
  const form = new FormData();
  form.append("pr_url", prUrl);
  form.append("file", file, file.name || "attachment");
  return fetchPullRequestEditResource<PullRequestAttachment>(conversationId, "attachments", {
    form,
  });
}

export const MAX_PULL_REQUEST_COMMENT_CHARACTERS = 65536;

/** Match Python's Unicode code-point length, including astral characters. */
export function pullRequestCommentTooLong(body: string): boolean {
  return [...body].length > MAX_PULL_REQUEST_COMMENT_CHARACTERS;
}

function commentPostingError(error: Error): string {
  const uncertain =
    !(error instanceof RunnerOfflineError) &&
    (!(error instanceof PullRequestApiError) || error.status >= 500);
  return uncertain && !/check github before retrying/i.test(error.message)
    ? `${error.message} Check GitHub before retrying if the comment may have been sent.`
    : error.message;
}

export interface PullRequestCommentDraft {
  body: string;
  pending: boolean;
  error: string | null;
  anchor?: ReviewThreadAnchor;
  destination?: "github" | "local";
}

const reviewCommentDestination = createStoredChoicePreference(
  "omnigent:pr-comment-destination",
  ["github", "local"],
  "github",
);

function usePullRequestCommentDraft(key: readonly string[]) {
  const queryClient = useQueryClient();
  // React Query re-renders a moment after a write. A field showing the draft must re-render
  // within its input event, or React resets the field and the caret jumps to the end.
  const [, showWrite] = useReducer((writes: number) => writes + 1, 0);
  const initialDraft: PullRequestCommentDraft = { body: "", pending: false, error: null };
  const { data: draft = initialDraft } = useQuery<PullRequestCommentDraft>({
    queryKey: key,
    queryFn: skipToken,
    initialData: initialDraft,
    enabled: false,
    gcTime: 24 * 60 * 60 * 1000,
  });
  const updateDraft = (update: Partial<PullRequestCommentDraft>) => {
    queryClient.setQueryData<PullRequestCommentDraft>(key, (current) =>
      current ? { ...current, ...update } : current,
    );
    showWrite();
  };
  return { draft, updateDraft };
}

function commentDraftKey(conversationId: string, prUrl: string, threadId?: string) {
  return ["github-comment-draft", conversationId, prUrl, ...(threadId ? [threadId] : [])] as const;
}

function mergePostedComments(comments: PullRequestComment[], posted: PullRequestComment[]) {
  const urls = new Set(comments.map((comment) => comment.url));
  return [...comments, ...posted.filter((comment) => !urls.has(comment.url))].sort((left, right) =>
    (left.created_at ?? "").localeCompare(right.created_at ?? ""),
  );
}

/** A PR-scoped draft survives tab/session switches and settles even after unmount. */
export function usePullRequestCommentComposer(
  conversationId: string,
  prUrl: string,
  threadId?: string,
) {
  const queryClient = useQueryClient();
  const key = commentDraftKey(conversationId, prUrl, threadId);
  const { draft, updateDraft } = usePullRequestCommentDraft(key);
  const mutation = useMutation({
    mutationKey: ["github-comment-create", conversationId, prUrl, ...(threadId ? [threadId] : [])],
    retry: false,
    mutationFn: ({
      body,
      conversationId: targetSessionId,
      prUrl: targetPrUrl,
      threadId: targetThreadId,
    }: {
      body: string;
      conversationId: string;
      prUrl: string;
      threadId?: string;
    }) =>
      fetchPullRequestEditResource<{ comment: PullRequestComment & { id?: string } }>(
        targetSessionId,
        targetThreadId
          ? `review-threads/${encodeURIComponent(targetThreadId)}/replies`
          : "comments",
        {
          body: { pr_url: targetPrUrl, body },
        },
      ),
    onSuccess: async (
      { comment },
      { conversationId: targetSessionId, prUrl: targetPrUrl, threadId: targetThreadId },
    ) => {
      const queryKey = targetThreadId
        ? ["github-review-threads", targetSessionId, targetPrUrl]
        : ["github-info", targetSessionId];
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(commentDraftKey(targetSessionId, targetPrUrl, targetThreadId), {
        body: "",
        pending: false,
        error: null,
      });
      if (targetThreadId) {
        queryClient.setQueriesData<ReviewThreadsPage>(
          { queryKey },
          (page) => page && appendReviewReply(page, targetThreadId, comment as ReviewComment),
        );
        void queryClient.invalidateQueries({ queryKey });
      } else {
        queryClient.setQueriesData<PullRequestInfo>({ queryKey }, (info) =>
          info?.pr && info.selected_pr_url === targetPrUrl
            ? {
                ...info,
                pr: {
                  ...info.pr,
                  comments: mergePostedComments(info.pr.comments ?? [], [comment]),
                },
              }
            : info,
        );
      }
    },
    onError: (
      error: Error,
      { conversationId: targetSessionId, prUrl: targetPrUrl, threadId: targetThreadId },
    ) =>
      queryClient.setQueryData<PullRequestCommentDraft>(
        commentDraftKey(targetSessionId, targetPrUrl, targetThreadId),
        (current) => current && { ...current, pending: false, error: commentPostingError(error) },
      ),
  });
  return {
    draft,
    setBody: (body: string) => updateDraft({ body, error: null }),
    post: () => {
      const current = queryClient.getQueryData<PullRequestCommentDraft>(key);
      if (
        !current ||
        current.pending ||
        !current.body.trim() ||
        pullRequestCommentTooLong(current.body)
      )
        return;
      updateDraft({ pending: true, error: null });
      mutation.mutate({ body: current.body, conversationId, prUrl, threadId });
    },
  };
}

/** Keep a new conversation's text and coordinates together until the write settles. */
export function usePullRequestReviewThreadComposer(
  conversationId: string,
  prUrl: string,
  path: string,
  headSha: string,
  baseSha: string,
) {
  const serverInfo = useServerInfo();
  const localSupported = serverInfo !== "loading" && serverInfo.comment_anchor_metadata === true;
  const queryClient = useQueryClient();
  const key = ["github-new-review-thread", conversationId, prUrl, path];
  const { draft, updateDraft } = usePullRequestCommentDraft(key);
  const stale =
    !!draft.anchor && (draft.anchor.head_sha !== headSha || draft.anchor.base_sha !== baseSha);
  const mutation = useMutation({
    retry: false,
    mutationFn: (target: {
      conversationId: string;
      prUrl: string;
      body: string;
      anchor: ReviewThreadAnchor;
      key: string[];
      local: boolean;
    }): Promise<{
      thread: ReviewThread | null;
      comment?: Comment;
    }> =>
      target.local
        ? createComment(target.conversationId, {
            path: target.anchor.path,
            body: target.body,
            start_index: 0,
            end_index: 0,
            anchor_metadata: {
              pr_url: target.prUrl,
              side: target.anchor.side,
              line: target.anchor.line,
              start_line: target.anchor.start_line,
              head_sha: target.anchor.head_sha,
              base_sha: target.anchor.base_sha,
            },
          }).then((comment) => ({ thread: null, comment }))
        : fetchPullRequestEditResource<{ thread: ReviewThread }>(
            target.conversationId,
            "review-threads",
            {
              body: { pr_url: target.prUrl, body: target.body, anchor: target.anchor },
            },
          ),
    onSuccess: async ({ thread, comment }, target) => {
      if (target.local) {
        queryClient.setQueryData(target.key, {
          body: "",
          pending: false,
          error: null,
        });
        void queryClient.invalidateQueries({ queryKey: ["comments", target.conversationId] });
        if (comment) requestLocalReviewContext(comment);
        return;
      }
      if (!thread) return;
      await queryClient.cancelQueries({
        queryKey: ["github-review-threads", target.conversationId, target.prUrl],
      });
      queryClient.setQueryData(target.key, { body: "", pending: false, error: null });
      queryClient.setQueriesData<ReviewThreadsPage>(
        { queryKey: ["github-review-threads", target.conversationId, target.prUrl] },
        (page) =>
          page &&
          page.head_sha === target.anchor.head_sha &&
          page.base_sha === target.anchor.base_sha
            ? {
                ...page,
                data: [...page.data.filter((existing) => existing.id !== thread.id), thread],
              }
            : page,
      );
      void queryClient.invalidateQueries({
        queryKey: ["github-review-threads", target.conversationId, target.prUrl],
      });
    },
    onError: (error: Error, target) => {
      if (target.local)
        void queryClient.invalidateQueries({ queryKey: ["comments", target.conversationId] });
      queryClient.setQueryData<PullRequestCommentDraft>(
        target.key,
        (current) =>
          current && {
            ...current,
            pending: false,
            error: target.local ? error.message : commentPostingError(error),
          },
      );
    },
  });
  return {
    draft,
    stale,
    setBody: (body: string) => updateDraft({ body, error: null }),
    setDestination: (destination: "github" | "local") => {
      if (!draft.pending) {
        updateDraft({ destination, error: null });
        reviewCommentDestination.write(destination);
      }
    },
    selectLines: (
      lines: Pick<ReviewThreadAnchor, "side" | "line" | "start_line">,
      destinationOverride?: PullRequestCommentDraft["destination"],
    ) => {
      const current = queryClient.getQueryData<PullRequestCommentDraft>(key);
      if (current && !current.pending)
        updateDraft({
          anchor: { ...lines, path, head_sha: headSha, base_sha: baseSha },
          destination:
            destinationOverride ??
            current.destination ??
            (current.anchor || !localSupported ? "github" : reviewCommentDestination.read()),
          error: null,
        });
    },
    cancel: () => {
      if (!draft.pending)
        updateDraft({ anchor: undefined, body: "", error: null, destination: undefined });
    },
    post: () => {
      const current = queryClient.getQueryData<PullRequestCommentDraft>(key);
      if (
        !current?.anchor ||
        current.pending ||
        !current.body.trim() ||
        pullRequestCommentTooLong(current.body)
      )
        return;
      if (current.anchor.head_sha !== headSha || current.anchor.base_sha !== baseSha) {
        updateDraft({ error: "The pull request changed. Reselect the lines before posting." });
        return;
      }
      if (current.destination === "local" && !localSupported) {
        updateDraft({ error: "Agent comments require a newer server. Your draft is saved." });
        return;
      }
      updateDraft({ pending: true, error: null });
      mutation.mutate({
        conversationId,
        prUrl,
        body: current.body,
        anchor: current.anchor,
        key,
        local: current.destination === "local",
      });
    },
  };
}
