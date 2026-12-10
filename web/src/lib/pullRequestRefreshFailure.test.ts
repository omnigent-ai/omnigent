import { describe, expect, it } from "vitest";
import { lostLoadedPullRequest, lostPullRequestReason } from "@/lib/pullRequestRefreshFailure";
import {
  normalizePullRequestInfo,
  type PullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";

const PR = "https://github.com/acme/app/pull/7";
const ACCOUNT = { login: "octocat", host: "github.com", active: true, state: "success" };

function info(overrides: Partial<PullRequestInfo> = {}) {
  return normalizePullRequestInfo({
    object: "session.github.info",
    available: true,
    provider: "github",
    gh_available: true,
    authenticated: true,
    accounts: [ACCOUNT],
    selected_account: "octocat",
    repo: { name_with_owner: "acme/app" },
    selected_pr_url: PR,
    pr: { number: 7, url: PR, title: "Add offline PRs", state: "OPEN" },
    ...overrides,
  } as PullRequestInfo);
}

const SHOWN = info();
// The host's answer once `gh pr view` failed: signed in, no PR, not authenticated.
const UNOPENED = { authenticated: false, pr: null };

describe("lostLoadedPullRequest", () => {
  it.each([
    ["gh pr view failed", UNOPENED, true],
    ["the repository didn't resolve", { pr: null, repo: null }, true],
    ["the account's check gave no answer", { ...UNOPENED, accounts_check: "failed" }, true],
    [
      "the host kept its last account through a check with no answer",
      { ...UNOPENED, accounts: [], accounts_check: "failed" },
      true,
    ],
    ["gh's check of the account timed out", { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "timeout" }] }, true],
    ["an older host that lists no accounts", { ...UNOPENED, accounts: undefined }, true],
    // gh's definite answers about the sign-in show, as on a first read.
    ["gh answers the host is signed out", { ...UNOPENED, accounts: [] }, false],
    ["gh answers the account's token fails", { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "error" }] }, false],
    ["the PR came back", {}, false],
    ["the workspace has no remote", { ...UNOPENED, reason: "no_remote" }, false],
    ["the workspace isn't a git repo", { available: false, reason: "not_a_git_repo" }, false],
    ["gh isn't installed", { ...UNOPENED, gh_available: false }, false],
    ["the answer is another PR's", { ...UNOPENED, selected_pr_url: `${PR}0` }, false],
  ] as const)("when %s: %s", (_case, overrides, lost) => {
    expect(lostLoadedPullRequest(SHOWN, info(overrides as Partial<PullRequestInfo>))).toBe(lost);
  });

  it("never holds a first read, or one after a read that had no PR", () => {
    const unopened = info(UNOPENED);
    expect(lostLoadedPullRequest(undefined, unopened)).toBe(false);
    expect(lostLoadedPullRequest(unopened, unopened)).toBe(false);
  });

  it("says why the read lost the PR", () => {
    expect(lostPullRequestReason(info(UNOPENED))).toMatch(/couldn’t open the repository/);
    expect(
      lostPullRequestReason(info({ ...UNOPENED, accounts: [], accounts_check: "failed" })),
    ).toMatch(/sign-in/);
    expect(
      lostPullRequestReason(
        info({
          ...UNOPENED,
          accounts: [{ login: "octocat", host: "github.com", active: true, state: "timeout" }],
        }),
      ),
    ).toMatch(/in time/);
  });
});
