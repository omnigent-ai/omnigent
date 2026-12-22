// What the Pull Requests panel can truthfully say when the host's GitHub CLI
// can't reach the repo, from the fields the host already sends. Each state
// claims only what the payload proves: an empty account list can also mean the
// check failed, so it is never read as "signed out".

import type {
  NormalizedPullRequestInfo,
  PullRequestAccount,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { gitProviderCopy } from "@/lib/gitProviders";
import { namedCodeHost } from "@/lib/codeHosts";
import { activeRateLimit, rateLimitResumesAt } from "@/lib/githubRateLimit";

/** The GitHub provider's general guidance, kept for hosts too old to say more. */
const GITHUB_COPY = gitProviderCopy("github");

/** How gh's own check of one account went, as `gh auth status` reported it. */
export type AccountCheck = "passed" | "failed" | "timed-out" | "unchecked";

export interface RecoveryAccount {
  login: string;
  host: string | null;
  check: AccountCheck;
}

/** Why GitHub gave the host no answer for the PR; the page retries these. */
export type PullRequestNoAnswerReason = "timed_out" | "rate_limited" | "unavailable";
/** Why GitHub refused the host's read of the PR. */
export type PullRequestFailedReadReason =
  | "auth_required"
  | "bad_credentials"
  | "sso_required"
  | "ip_allow_list"
  | "token_scopes"
  | "not_found"
  | "forbidden"
  | "other";

/** How the host's `gh pr view` ended, from its closed `pr_read` and `pr_read_reason` codes. */
export type PullRequestRead =
  | { outcome: "answered" }
  | { outcome: "no_answer"; reason: PullRequestNoAnswerReason }
  | { outcome: "failed"; reason: PullRequestFailedReadReason };

const NO_ANSWER_REASONS: readonly string[] = ["timed_out", "rate_limited", "unavailable"];
const FAILED_READ_REASONS: readonly string[] = [
  "auth_required",
  "bad_credentials",
  "sso_required",
  "ip_allow_list",
  "token_scopes",
  "not_found",
  "forbidden",
  "other",
];

/**
 * The host's outcome for a PR read, or null for a host too old to send one (or an unknown
 * outcome), which keeps today's path. An unknown reason reads as `unavailable` or `other`.
 */
export function pullRequestRead(info: {
  pr_read?: string;
  pr_read_reason?: string;
}): PullRequestRead | null {
  const reason = info.pr_read_reason ?? "";
  switch (info.pr_read) {
    case "answered":
      return { outcome: "answered" };
    case "no_answer":
      return {
        outcome: "no_answer",
        reason: NO_ANSWER_REASONS.includes(reason)
          ? (reason as PullRequestNoAnswerReason)
          : "unavailable",
      };
    case "failed":
      return {
        outcome: "failed",
        reason: FAILED_READ_REASONS.includes(reason)
          ? (reason as PullRequestFailedReadReason)
          : "other",
      };
    default:
      return null;
  }
}

/** A refused read that means the host's GitHub sign-in itself is gone or broken. */
export function isSignInReadReason(reason: PullRequestFailedReadReason): boolean {
  return reason === "auth_required" || reason === "bad_credentials";
}

/** Fixed plain-text copy per read reason; none of GitHub's own text is ever shown. */
const PULL_REQUEST_READ_COPY: Record<
  | PullRequestNoAnswerReason
  | Exclude<PullRequestFailedReadReason, "auth_required" | "bad_credentials">,
  string
> = {
  timed_out: "GitHub didn’t answer the session’s host in time. Retrying.",
  rate_limited: "GitHub is rate limiting the session’s host. Retrying.",
  unavailable: "GitHub couldn’t be reached from the session’s host. Retrying.",
  not_found: "GitHub says this pull request doesn’t exist, or the account can’t see it.",
  forbidden: "GitHub refused this account access to this pull request.",
  sso_required: "This organization needs the account authorized for SSO.",
  ip_allow_list: "This organization’s IP allow list blocks the session’s host.",
  token_scopes: "The account’s token is missing a scope GitHub needs for this read.",
  other: "GitHub couldn’t open this pull request.",
};
const SIGN_IN_READ_COPY = "The session’s host couldn’t confirm its GitHub sign-in.";

/** The fixed copy for why a PR read gave no PR. */
export function pullRequestReadCopy(
  reason: PullRequestNoAnswerReason | PullRequestFailedReadReason,
): string {
  if (reason === "auth_required" || reason === "bad_credentials") return SIGN_IN_READ_COPY;
  return PULL_REQUEST_READ_COPY[reason];
}

export type CodeHostRecovery =
  /** GitHub refused the host's read of the PR, for a reason the host named. */
  | {
      kind: "read-failed";
      reason: Exclude<PullRequestFailedReadReason, "auth_required" | "bad_credentials">;
      accounts: RecoveryAccount[];
      canPickAccount: boolean;
    }
  /**
   * GitHub gave the host no answer for the PR; the page keeps retrying. `canPickAccount`: another
   * account can be chosen, such as the one that worked before a switch.
   */
  | { kind: "read-no-answer"; reason: PullRequestNoAnswerReason; canPickAccount: boolean }
  /** gh reports no working sign-in and lists no accounts, or its check failed. */
  | { kind: "not-signed-in-or-unchecked"; signInHost: string | null }
  /**
   * gh lists accounts, but none passed its check, or GitHub refused the chosen one's sign-in.
   * `canPickAccount`: GitHub refused the read, and another account can be chosen instead.
   */
  | {
      kind: "sign-in-not-working";
      accounts: RecoveryAccount[];
      signInHost: string | null;
      canPickAccount: boolean;
    }
  /** Every account's check timed out: GitHub didn't answer the host in time. */
  | { kind: "check-timed-out" }
  /**
   * An account works, but the repository didn't open, and the host didn't say why: the
   * workspace branch's read, or a host too old to classify one PR's read.
   */
  | { kind: "repo-check-failed"; accounts: RecoveryAccount[]; canPickAccount: boolean }
  /** Signed in, but gh didn't say which accounts it has (an older gh). */
  | { kind: "repo-unreachable" }
  /** A host too old to list accounts; it may not even know whether gh is signed in. */
  | { kind: "unknown" }
  /**
   * GitHub is rate limiting the host's login, and no check found its sign-in broken; reads
   * resume at `resumesAt`, or shortly when GitHub didn't say. `host` when the host knew it.
   * `canPickAccount`: another account can be chosen, as for a read with no answer.
   */
  | {
      kind: "rate-limited";
      host: string | null;
      resumesAt: string | null;
      canPickAccount: boolean;
    };

export type UnsupportedRemoteRecovery =
  /** A registered named host whose pull requests this view can't show; `label` names it. */
  | { kind: "named-host-remote"; host: string; label: string }
  | { kind: "other-host-remote"; host: string }
  | { kind: "unknown-remote" };

const HOST =
  /^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/;
const GITHUB_DOT_COM = "github.com";

function accountCheck(state: string | null): AccountCheck {
  if (state === "success") return "passed";
  if (state === "error") return "failed";
  if (state === "timeout") return "timed-out";
  return "unchecked";
}

function recoveryAccount(account: PullRequestAccount): RecoveryAccount {
  return { login: account.login, host: account.host, check: accountCheck(account.state) };
}

/** The lower-cased host of an https URL, or null. */
function httpsHost(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    const host = parsed.hostname.toLowerCase();
    return parsed.protocol === "https:" && HOST.test(host) ? host : null;
  } catch {
    return null;
  }
}

/**
 * The host to sign in to, from evidence about the repo only: the selected PR's
 * URL, or the host every tracked PR shares. Account hosts aren't evidence, since
 * a github.com repo can sit next to an Enterprise-only sign-in.
 */
export function signInHostEvidence(info: NormalizedPullRequestInfo): string | null {
  const selected = httpsHost(info.selected_pr_url);
  if (selected) return selected;
  const hosts = new Set((info.prs ?? []).map((pr) => httpsHost(pr.url)));
  if (hosts.size !== 1) return null;
  return [...hosts][0];
}

/**
 * The recovery state for a GitHub workspace whose repo didn't resolve, or null
 * when the repo resolved or another provider serves the workspace (it keeps its
 * own guidance).
 */
export function githubRecovery(info: NormalizedPullRequestInfo): CodeHostRecovery | null {
  if (info.provider !== "github") return null;
  const { auth } = info;
  const read = pullRequestRead(info);
  const signedOut = listingSaysSignedOut(info);
  // A sign-in gh checked and found broken outranks a rate limit on the PR read.
  const limit = signedOut ? null : activeRateLimit(info);
  const rateLimited = limit
    ? ({
        kind: "rate-limited",
        host: limit.host ?? null,
        resumesAt: rateLimitResumesAt(limit),
        canPickAccount: info.capabilities.account_switching && (auth.accounts ?? []).length > 1,
      } as const)
    : null;
  if (rateLimited && read && read.outcome !== "answered") return rateLimited;
  // A sign-in gh checked and found broken outranks why the PR read failed.
  if (read && read.outcome !== "answered" && !signedOut) {
    return pullRequestReadRecovery(info, read);
  }
  if (auth.authenticated && info.repo?.name_with_owner) return null;
  if (rateLimited) return rateLimited;
  const accounts = auth.accounts;
  if (accounts === null) {
    // Older hosts count a missing `authenticated` as signed in, so this proves nothing more.
    return auth.authenticated
      ? { kind: "unknown" }
      : { kind: "not-signed-in-or-unchecked", signInHost: signInHostEvidence(info) };
  }
  if (accounts.length === 0) {
    return auth.authenticated
      ? { kind: "repo-unreachable" }
      : { kind: "not-signed-in-or-unchecked", signInHost: signInHostEvidence(info) };
  }
  const listed = accounts.map(recoveryAccount);
  const working = listed.filter((account) => account.check === "passed");
  if (working.length === 0) {
    if (listed.every((account) => account.check === "timed-out"))
      return { kind: "check-timed-out" };
    return {
      kind: "sign-in-not-working",
      accounts: listed,
      signInHost: signInHostEvidence(info),
      // No listed account works, so none is worth switching to.
      canPickAccount: false,
    };
  }
  // The panel's account selector offers every listed account where the provider can switch.
  const canPickAccount = info.capabilities.account_switching && accounts.length > 1;
  return { kind: "repo-check-failed", accounts: working, canPickAccount };
}

/**
 * Whether `gh auth status` answered and found every listed account failing. An empty listing (an
 * older gh's plain check gives one), an unchecked or timed-out account, or a check with no answer
 * says nothing.
 */
export function listingSaysSignedOut(info: NormalizedPullRequestInfo): boolean {
  const accounts = info.auth.accounts;
  if (info.auth.authenticated || info.accounts_check === "failed" || !accounts?.length) {
    return false;
  }
  return accounts.every((account) => account.state === "error");
}

/** The recovery for a PR read the host classified; the account listing may be minutes old. */
function pullRequestReadRecovery(
  info: NormalizedPullRequestInfo,
  read: Exclude<PullRequestRead, { outcome: "answered" }>,
): CodeHostRecovery {
  const accounts = info.auth.accounts ?? [];
  // The read was the chosen account's: another may be the one that worked, as before a switch.
  const canPickAccount = info.capabilities.account_switching && accounts.length > 1;
  if (read.outcome === "no_answer") {
    return { kind: "read-no-answer", reason: read.reason, canPickAccount };
  }
  const { reason } = read;
  // No account for the host and no reason given: gh isn't set up for it, so the host read nothing.
  const noAccount = accounts.length === 0 && reason === "other";
  if (reason === "auth_required" || reason === "bad_credentials" || noAccount) {
    return accounts.length
      ? {
          kind: "sign-in-not-working",
          accounts: accounts.map(recoveryAccount),
          signInHost: signInHostEvidence(info),
          canPickAccount,
        }
      : { kind: "not-signed-in-or-unchecked", signInHost: signInHostEvidence(info) };
  }
  return { kind: "read-failed", reason, accounts: accounts.map(recoveryAccount), canPickAccount };
}

/** What a remote no provider claims says about where its pull requests live. */
export function unsupportedRemoteRecovery(
  remoteHost: string | undefined,
): UnsupportedRemoteRecovery {
  const host = remoteHost?.toLowerCase();
  if (!host || !HOST.test(host)) return { kind: "unknown-remote" };
  const named = namedCodeHost(host);
  if (named) return { kind: "named-host-remote", host, label: named.copy.label };
  return { kind: "other-host-remote", host };
}

/** The sign-in command for a host, naming it only when it isn't github.com. */
export function githubSignInCommand(host: string | null): string {
  return host && host !== GITHUB_DOT_COM ? `gh auth login --hostname ${host}` : "gh auth login";
}

/** How an account's check reads beside its login. */
export function accountCheckLabel(check: AccountCheck): string {
  switch (check) {
    case "passed":
      return "signed in";
    case "failed":
      return "failed gh’s sign-in check";
    case "timed-out":
      return "sign-in check timed out";
    case "unchecked":
      return "sign-in couldn’t be checked";
  }
}

/**
 * Where the panel runs. Desktop reads GitHub with the computer's own account,
 * so it never sends people to sign in on the session's host; web and mobile do.
 */
export type RecoverySurface = { kind: "web" } | { kind: "desktop"; device: string };

/** A checkout with no git remote has no repository to read, whichever account is signed in. */
export const NO_REMOTE_COPY = {
  title: "This checkout has no remote",
  hint: "Add a GitHub remote (`git remote add origin <url>`) to see this branch’s pull request.",
};

const SSO_HINT = "For an organization with SSO, authorize the account for that organization.";
const REPO_CHECK_FAILED_TITLE = "Couldn’t open this repository";
function rateLimitedCopy(recovery: { host: string | null; resumesAt: string | null }) {
  const where = recovery.host ? ` on ${recovery.host}` : "";
  const when = recovery.resumesAt ? `around ${recovery.resumesAt}` : "shortly";
  return {
    title: "GitHub is rate limiting the session’s host",
    hint: `The host’s GitHub login has used its API budget${where}. Pull requests load again ${when}.`,
  };
}

const CHECK_TIMED_OUT = {
  title: "Checking GitHub timed out",
  hint: "The session’s host didn’t hear back from GitHub in time. Check again in a moment.",
};

const READ_FAILED_TITLE = "Couldn’t open this pull request";
const READ_NO_ANSWER_TITLE = "GitHub didn’t answer";

function readFailedHint(reason: PullRequestFailedReadReason, canPickAccount: boolean): string {
  const next = canPickAccount ? "Check again, or pick another account." : "Check again.";
  return `${pullRequestReadCopy(reason)} ${next}`;
}

/** `hint`, saying the picker beside it can choose another account where it shows. */
function orPickAnother(hint: string, canPickAccount: boolean): string {
  return canPickAccount ? `${hint} Or pick another account.` : hint;
}

/** Missing access and a failed request look the same from the host, so the copy names both. */
function repoCheckFailedHint(subject: string, canPickAccount: boolean): string {
  const next = canPickAccount ? "Check again, or pick another account." : "Check again.";
  return `${subject} is signed in to GitHub but couldn’t open this repository. The account may not have access, or GitHub didn’t answer. ${next} ${SSO_HINT}`;
}

/** The copy for a recovery state; `backticked` text renders as code. */
export function githubRecoveryCopy(
  recovery: CodeHostRecovery,
  surface: RecoverySurface = { kind: "web" },
): { title: string; hint: string } {
  if (surface.kind === "desktop") return desktopRecoveryCopy(recovery, surface.device);
  return webRecoveryCopy(recovery);
}

function desktopRecoveryCopy(
  recovery: CodeHostRecovery,
  device: string,
): { title: string; hint: string } {
  const notYet = `Omnigent can’t load pull requests with ${device}’s GitHub account yet.`;
  switch (recovery.kind) {
    case "read-failed":
      return {
        title: READ_FAILED_TITLE,
        hint: readFailedHint(recovery.reason, recovery.canPickAccount),
      };
    case "read-no-answer":
      return {
        title: READ_NO_ANSWER_TITLE,
        hint: orPickAnother(pullRequestReadCopy(recovery.reason), recovery.canPickAccount),
      };
    case "not-signed-in-or-unchecked":
      return {
        title: "Can’t load this session’s pull requests",
        hint: `The GitHub CLI on the session’s host has no working sign-in, or Omnigent couldn’t check it. ${notYet}`,
      };
    case "sign-in-not-working":
      return {
        title: "GitHub sign-in on the session’s host isn’t working",
        hint: orPickAnother(notYet, recovery.canPickAccount),
      };
    case "check-timed-out":
      return CHECK_TIMED_OUT;
    case "rate-limited":
      return rateLimitedCopy(recovery);
    case "repo-check-failed":
      return {
        title: REPO_CHECK_FAILED_TITLE,
        hint: repoCheckFailedHint("The session’s host", recovery.canPickAccount),
      };
    case "repo-unreachable":
      return {
        title: "Can’t reach this repository",
        hint: `The GitHub CLI on the session’s host is signed in but couldn’t open this repository. ${notYet}`,
      };
    case "unknown":
      return {
        title: "Can’t reach this repository",
        hint: `The session’s host couldn’t open this repository. ${notYet}`,
      };
  }
}

function webRecoveryCopy(recovery: CodeHostRecovery): { title: string; hint: string } {
  switch (recovery.kind) {
    case "read-failed":
      return {
        title: READ_FAILED_TITLE,
        hint: readFailedHint(recovery.reason, recovery.canPickAccount),
      };
    case "read-no-answer":
      return {
        title: READ_NO_ANSWER_TITLE,
        hint: orPickAnother(pullRequestReadCopy(recovery.reason), recovery.canPickAccount),
      };
    case "not-signed-in-or-unchecked":
      return {
        title: "Sign in to GitHub on the host",
        hint: `The GitHub CLI on the session’s host has no working sign-in, or Omnigent couldn’t check it. Run \`${githubSignInCommand(recovery.signInHost)}\` on the host, then check again.`,
      };
    case "sign-in-not-working":
      return {
        title: "GitHub sign-in on the host isn’t working",
        hint: orPickAnother(
          `Run \`${githubSignInCommand(recovery.signInHost)}\` on the host to sign in again, or \`gh auth status\` to see what failed.`,
          recovery.canPickAccount,
        ),
      };
    case "check-timed-out":
      return CHECK_TIMED_OUT;
    case "rate-limited":
      return rateLimitedCopy(recovery);
    case "repo-check-failed":
      return {
        title: REPO_CHECK_FAILED_TITLE,
        hint: recovery.canPickAccount
          ? repoCheckFailedHint("The session’s host", true)
          : `${repoCheckFailedHint("The session’s host", false)} To add another account, run \`gh auth login\` on the host.`,
      };
    case "repo-unreachable":
      return {
        title: "Can’t reach this repository",
        hint: "The GitHub CLI on the host is signed in but couldn’t open this repository. Run `gh auth status` on the host to see which account it uses.",
      };
    case "unknown":
      return {
        title: "Can’t reach the upstream repo",
        hint: GITHUB_COPY.repoUnresolvedHint ?? GITHUB_COPY.authHint,
      };
  }
}
