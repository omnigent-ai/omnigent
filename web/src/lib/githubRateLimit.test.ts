// While GitHub rate limits the host, the page keeps its PR and says so, not that the sign-in failed.

import { afterEach, describe, expect, it, vi } from "vitest";
import type * as CapabilitiesModule from "@/lib/capabilities";
import { githubRecovery, githubRecoveryCopy } from "@/lib/codeHostRecovery";
import { activeRateLimit } from "@/lib/githubRateLimit";
import {
  lostLoadedPullRequest,
  lostPullRequestReason,
  refreshFailureReason,
} from "@/lib/pullRequestRefreshFailure";
import {
  normalizePullRequestInfo,
  type PullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";

// The `github_read_budget` flag, read at each use; on by default, as on the server.
const budget = vi.hoisted(() => ({ on: true }));
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  githubReadBudgetEnabled: () => budget.on,
}));

const NOW = Date.UTC(2026, 11, 11, 12, 0, 0);
const PR = "https://ghe.example.com/acme/app/pull/7";
// A rate-limiting gh wrapper says when to retry, so the host knows when reads resume.
const LIMIT = { host: "ghe.example.com", until: NOW / 1000 + 600, kind: "local" as const };

function info(overrides: Partial<PullRequestInfo> = {}) {
  return normalizePullRequestInfo({
    object: "session.github.info",
    available: true,
    provider: "github",
    gh_available: true,
    authenticated: true,
    accounts: [{ login: "octocat", host: "ghe.example.com", active: true, state: "success" }],
    repo: { name_with_owner: "acme/app" },
    selected_pr_url: PR,
    pr: { number: 7, url: PR, title: "Add offline PRs", state: "OPEN" },
    ...overrides,
  } as PullRequestInfo);
}

// The host's answer while held, its token check rate limited too: no PR, and no listing answered.
const HELD = info({
  authenticated: false,
  pr: null,
  accounts: [],
  accounts_check: "failed",
  rate_limited: LIMIT,
});

// GraphQL is held, but the REST token check answered: GitHub refused the account's sign-in.
// With the flag off, the host reports a token check that failed on a limit this way too.
const SIGN_IN_FAILED = info({
  authenticated: false,
  pr: null,
  accounts: [{ login: "octocat", host: "ghe.example.com", active: true, state: "error" }],
  rate_limited: LIMIT,
});
const READ = { pr_read: "no_answer", pr_read_reason: "rate_limited" } as const;

afterEach(() => {
  budget.on = true;
  vi.useRealTimers();
});

describe("a rate-limited read", () => {
  it("keeps the shown PR and says GitHub is rate limiting, not that the sign-in failed", () => {
    vi.useFakeTimers({ now: NOW });
    expect(lostLoadedPullRequest(info(), HELD)).toBe(true);
    expect(lostPullRequestReason(HELD)).toMatch(
      /^GitHub is rate limiting the session’s host on ghe\.example\.com\. Reads resume around /,
    );
  });

  it("lets a sign-in GitHub refused replace the PR, whatever the limit", () => {
    vi.useFakeTimers({ now: NOW });
    expect(lostLoadedPullRequest(info(), SIGN_IN_FAILED)).toBe(false);
    expect(refreshFailureReason(info(), { ...SIGN_IN_FAILED, ...READ })).toBeNull();
    expect(githubRecovery(SIGN_IN_FAILED)?.kind).toBe("sign-in-not-working");
    expect(githubRecovery({ ...SIGN_IN_FAILED, ...READ })?.kind).toBe("sign-in-not-working");
  });

  it("explains itself where no PR was shown yet", () => {
    vi.useFakeTimers({ now: NOW });
    const recovery = githubRecovery(HELD);
    expect(recovery?.kind).toBe("rate-limited");
    const copy = githubRecoveryCopy(recovery!);
    expect(copy.title).toBe("GitHub is rate limiting the session’s host");
    // The account check may have been held too, so the page can't vouch for the sign-in.
    expect(copy.hint).not.toMatch(/sign-in/);
  });

  it("names the limit over the host's read outcome, with when reads resume", () => {
    vi.useFakeTimers({ now: NOW });
    const read = READ;
    const resumes =
      /^GitHub is rate limiting the session’s host on ghe\.example\.com\. Reads resume around /;
    // The usual case: the held account check kept the last good listing.
    const listed = info({ authenticated: false, pr: null, rate_limited: LIMIT, ...read });
    expect(githubRecovery(listed)?.kind).toBe("rate-limited");
    expect(refreshFailureReason(info(), listed)).toMatch(resumes);
    // The limited login listed unchecked beside a healthy one: either can be picked.
    const alternate = info({
      authenticated: false,
      pr: null,
      rate_limited: LIMIT,
      ...read,
      accounts: [
        { login: "octocat", host: "ghe.example.com", active: true, state: null },
        { login: "work", host: "ghe.example.com", active: false, state: "success" },
      ],
      accounts_check: "failed",
    });
    expect(githubRecovery(alternate)).toMatchObject({ kind: "rate-limited", canPickAccount: true });
    // A listing whose check was rate limited doesn't read as a sign-out.
    const failedListing = info({ ...HELD, ...read });
    expect(githubRecovery(failedListing)?.kind).toBe("rate-limited");
    expect(refreshFailureReason(info(), failedListing)).toMatch(resumes);
  });

  it("says reads resume shortly when GitHub gave no reset time, and lasts past a stated one", () => {
    vi.useFakeTimers({ now: NOW });
    const unsaid = info({ ...HELD, rate_limited: { kind: "primary", host: "ghe.example.com" } });
    expect(lostLoadedPullRequest(info(), unsaid)).toBe(true);
    expect(lostPullRequestReason(unsaid)).toBe(
      "GitHub is rate limiting the session’s host on ghe.example.com. Reads resume shortly.",
    );
    const hostless = info({ ...HELD, rate_limited: { kind: "secondary" } });
    expect(githubRecoveryCopy(githubRecovery(hostless)!).hint).toBe(
      "The host’s GitHub login has used its API budget. Pull requests load again shortly.",
    );
    // A stated end that has passed is no limit any more.
    expect(activeRateLimit(HELD, NOW + 601_000)).toBeNull();
    expect(activeRateLimit(unsaid, NOW + 601_000)).not.toBeNull();
  });

  it("reads as before with the flag off", () => {
    vi.useFakeTimers({ now: NOW });
    budget.on = false;
    expect(activeRateLimit(HELD, NOW)).toBeNull();
    // As today: every account failing gh's check reads as a sign-out, which replaces the PR.
    expect(lostLoadedPullRequest(info(), SIGN_IN_FAILED)).toBe(false);
    expect(githubRecovery(SIGN_IN_FAILED)?.kind).toBe("sign-in-not-working");
  });
});
