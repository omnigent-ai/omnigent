// Which reads that come back without a shown PR keep it, and why the page says they failed.

import { describe, expect, it } from "vitest";
import {
  keepsShownPullRequest,
  lostLoadedPullRequest,
  lostPullRequestReason,
  refreshFailureReason,
} from "@/lib/pullRequestRefreshFailure";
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
    [
      "gh's check of the account timed out",
      { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "timeout" }] },
      true,
    ],
    ["an older host that lists no accounts", { ...UNOPENED, accounts: undefined }, true],
    // An empty listing is also what an older gh's plain check gives, signed in or not.
    ["the host lists no account", { ...UNOPENED, accounts: [] }, true],
    [
      "an older gh, signed in, lists no account and the repo didn't resolve",
      { pr: null, repo: null, accounts: [] },
      true,
    ],
    [
      "an older gh didn't check the account",
      { ...UNOPENED, accounts: [{ ...ACCOUNT, state: null }] },
      true,
    ],
    // gh's definite answer that the sign-in fails shows, as on a first read.
    [
      "gh answers the account's token fails",
      { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "error" }] },
      false,
    ],
    ["the PR came back", {}, false],
    ["the workspace has no remote", { ...UNOPENED, reason: "no_remote" }, false],
    ["the workspace isn't a git repo", { available: false, reason: "not_a_git_repo" }, false],
    ["gh isn't installed", { ...UNOPENED, gh_available: false }, false],
    // Another provider answers a sign-in it can't make for certain: no credential, or a 401.
    [
      "Azure DevOps answers the host is signed out",
      {
        ...UNOPENED,
        provider: "azure_devops",
        gh_available: undefined,
        accounts: undefined,
        auth: {
          authenticated: false,
          hint: null,
          cli: { name: "az", available: true },
          accounts: null,
          selected_account: null,
        },
      },
      false,
    ],
    ["the answer is another PR's", { ...UNOPENED, selected_pr_url: `${PR}0` }, false],
  ] as const)("when %s: %s", (_case, overrides, lost) => {
    expect(lostLoadedPullRequest(SHOWN, info(overrides as Partial<PullRequestInfo>))).toBe(lost);
  });

  it.each([
    ["no answer", "no_answer", "rate_limited"],
    ["a refusal", "failed", "not_found"],
  ])("never keeps the shown PR for %s about another PR", (_case, pr_read, pr_read_reason) => {
    const other = info({ ...UNOPENED, selected_pr_url: `${PR}0`, pr_read, pr_read_reason });
    expect(keepsShownPullRequest(SHOWN, other)).toBe(false);
    // The same PR's failed read keeps it, whatever the case of its URL.
    const same = info({ ...UNOPENED, selected_pr_url: PR.toUpperCase(), pr_read, pr_read_reason });
    expect(keepsShownPullRequest(SHOWN, same)).toBe(true);
    expect(keepsShownPullRequest(info(UNOPENED), same)).toBe(false);
  });

  it("lets the next read through once the page forgot the PR's account", () => {
    // After an account switch, the new account's answer shows even when it can't open the PR.
    const forgotten = { ...SHOWN, account_changed: true as const };
    expect(lostLoadedPullRequest(forgotten, info(UNOPENED))).toBe(false);
  });

  it("never holds a first read, or one after a read that had no PR", () => {
    const unopened = info(UNOPENED);
    expect(lostLoadedPullRequest(undefined, unopened)).toBe(false);
    expect(lostLoadedPullRequest(unopened, unopened)).toBe(false);
  });

  it("says why the read lost the PR", () => {
    expect(lostPullRequestReason(info(UNOPENED))).toMatch(/couldn’t open the repository/);
    expect(
      lostPullRequestReason(
        info({ ...UNOPENED, provider: "azure_devops", gh_available: undefined }),
      ),
    ).not.toMatch(/GitHub/);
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

describe("refreshFailureReason", () => {
  const read = (pr_read: string, pr_read_reason?: string) =>
    info({ ...UNOPENED, pr_read, ...(pr_read_reason ? { pr_read_reason } : {}) });

  it("fails every read GitHub gave no answer for, first or later, with retrying copy", () => {
    const rateLimited = read("no_answer", "rate_limited");
    expect(refreshFailureReason(undefined, rateLimited)).toBe(
      "GitHub is rate limiting the session’s host. Retrying.",
    );
    expect(refreshFailureReason(SHOWN, rateLimited)).toBe(
      "GitHub is rate limiting the session’s host. Retrying.",
    );
  });

  it("keeps a shown PR through a refused read, with the host's reason", () => {
    expect(refreshFailureReason(SHOWN, read("failed", "not_found"))).toBe(
      "GitHub says this pull request doesn’t exist, or the account can’t see it.",
    );
    expect(refreshFailureReason(SHOWN, read("failed", "<b>x</b>"))).toBe(
      "GitHub couldn’t open this pull request.",
    );
  });

  it("takes a refused first read, and a refused sign-in, as the answer", () => {
    expect(refreshFailureReason(undefined, read("failed", "not_found"))).toBeNull();
    expect(refreshFailureReason(SHOWN, read("failed", "bad_credentials"))).toBeNull();
    expect(refreshFailureReason(SHOWN, read("failed", "auth_required"))).toBeNull();
  });

  it("takes an answer, and keeps the older guess for a host that doesn't classify", () => {
    expect(refreshFailureReason(SHOWN, info({ pr_read: "answered" }))).toBeNull();
    expect(refreshFailureReason(SHOWN, info(UNOPENED))).toBe(lostPullRequestReason(info(UNOPENED)));
    expect(refreshFailureReason(undefined, info(UNOPENED))).toBeNull();
  });
});

describe("refreshFailureReason when gh auth status says the sign-in is broken", () => {
  const broken = { ...UNOPENED, accounts: [{ ...ACCOUNT, state: "error" }] };

  it.each([
    ["failed", "other"],
    ["failed", "forbidden"],
    ["no_answer", "unavailable"],
  ])(
    "replaces a shown PR, and takes a first read, over a %s/%s PR read",
    (pr_read, pr_read_reason) => {
      const next = info({ ...broken, pr_read, pr_read_reason });
      expect(refreshFailureReason(SHOWN, next)).toBeNull();
      expect(refreshFailureReason(undefined, next)).toBeNull();
    },
  );
});

describe("refreshFailureReason after an account switch", () => {
  it("takes a no-answer read as the new account's answer, not the old account's PR", () => {
    const switched = { ...SHOWN, account_changed: true as const };
    const next = info({ ...UNOPENED, pr_read: "no_answer", pr_read_reason: "rate_limited" });
    expect(refreshFailureReason(switched, next)).toBeNull();
  });
});
