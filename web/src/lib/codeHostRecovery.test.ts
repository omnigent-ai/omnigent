import { describe, expect, it } from "vitest";
import {
  githubRecovery,
  githubRecoveryCopy,
  githubSignInCommand,
  signInHostEvidence,
  unsupportedRemoteRecovery,
} from "@/lib/codeHostRecovery";
import {
  normalizePullRequestInfo,
  type PullRequestAccount,
  type PullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { EXAMPLE_DEVICE_HOST, withPullRequestIntegrations } from "@/test/pullRequestIntegrations";

// Example Host stand-in hosts are recognized by name, as a build that registers Example Host does.
withPullRequestIntegrations({ namedCodeHosts: [EXAMPLE_DEVICE_HOST] });

function account(login: string, state: string | null, host = "github.com"): PullRequestAccount {
  return { login, state, host, active: false };
}

function info(
  overrides: Omit<Partial<PullRequestInfo>, "accounts"> & {
    accounts?: PullRequestAccount[] | null;
  },
) {
  const { accounts = null, authenticated = false, ...rest } = overrides;
  return normalizePullRequestInfo({
    object: "session.github.info",
    available: true,
    provider: "github",
    repo: null,
    auth: {
      authenticated,
      hint: null,
      cli: { name: "gh", available: true },
      accounts,
      selected_account: null,
    },
    ...rest,
  });
}

describe("githubRecovery", () => {
  it("doesn't claim signed-out from an empty account list", () => {
    expect(githubRecovery(info({ accounts: [] }))).toEqual({
      kind: "not-signed-in-or-unchecked",
      signInHost: null,
    });
    // An older gh lists no accounts even when signed in.
    expect(githubRecovery(info({ accounts: [], authenticated: true }))).toEqual({
      kind: "repo-unreachable",
    });
  });

  it("reports each account's check as gh observed it, never as expired", () => {
    const recovery = githubRecovery(
      info({ accounts: [account("a", "error"), account("b", "timeout"), account("c", null)] }),
    );
    expect(recovery).toEqual({
      kind: "sign-in-not-working",
      signInHost: null,
      accounts: [
        { login: "a", host: "github.com", check: "failed" },
        { login: "b", host: "github.com", check: "timed-out" },
        { login: "c", host: "github.com", check: "unchecked" },
      ],
      // None works, so none is worth switching to.
      canPickAccount: false,
    });
    expect(JSON.stringify(githubRecoveryCopy(recovery!))).not.toMatch(/expired/i);
  });

  it("reads a working account with no repo as a failed check, not as missing access", () => {
    const recovery = githubRecovery(
      info({
        authenticated: true,
        accounts: [account("work", "success"), account("old", "error")],
      }),
    )!;
    expect(recovery).toEqual({
      kind: "repo-check-failed",
      accounts: [{ login: "work", host: "github.com", check: "passed" }],
      canPickAccount: true,
    });
    // The host doesn't say why the repo didn't open; a network failure reads the same.
    for (const surface of [undefined, { kind: "desktop" as const, device: "this Mac" }]) {
      const { title, hint } = githubRecoveryCopy(recovery, surface);
      expect(title).toBe("Couldn’t open this repository");
      expect(`${title} ${hint}`).not.toMatch(/can’t see|can't see|can’t reach/i);
      expect(hint).toMatch(/may not have access, or GitHub didn’t answer/);
    }
  });

  it("reads every account check timing out as a timed-out check, not a broken sign-in", () => {
    const recovery = githubRecovery(
      info({ accounts: [account("a", "timeout"), account("b", "timeout", "ghe.example.com")] }),
    )!;
    expect(recovery).toEqual({ kind: "check-timed-out" });
    for (const surface of [undefined, { kind: "desktop" as const, device: "this Mac" }]) {
      const { title, hint } = githubRecoveryCopy(recovery, surface);
      expect(title).toBe("Checking GitHub timed out");
      expect(`${title} ${hint}`).not.toMatch(/sign-in|sign in|access/i);
    }
  });

  it("keeps an explicit failure beside a timeout as a sign-in problem", () => {
    expect(
      githubRecovery(info({ accounts: [account("a", "error"), account("b", "timeout")] }))?.kind,
    ).toBe("sign-in-not-working");
  });

  it("reads a working account beside a timed-out one as a failed repository check", () => {
    expect(
      githubRecovery(
        info({ authenticated: true, accounts: [account("a", "timeout"), account("b", "success")] }),
      ),
    ).toEqual({
      kind: "repo-check-failed",
      accounts: [{ login: "b", host: "github.com", check: "passed" }],
      canPickAccount: true,
    });
  });

  it("offers picking another account only where the selector can show", () => {
    const one = githubRecovery(info({ authenticated: true, accounts: [account("w", "success")] }))!;
    expect(one).toMatchObject({ kind: "repo-check-failed", canPickAccount: false });
    expect(githubRecoveryCopy(one).hint).not.toMatch(/Pick another account/);
    const locked = githubRecovery(
      info({
        authenticated: true,
        accounts: [account("a", "success"), account("b", "success")],
        capabilities: {
          account_switching: false,
          base_remote_selection: false,
          line_counts: true,
          linked_pr_diff: true,
        },
      }),
    )!;
    expect(locked).toMatchObject({ kind: "repo-check-failed", canPickAccount: false });
    expect(githubRecoveryCopy(locked).hint).not.toMatch(/Pick another account/);
  });

  it("keeps the provider's own guidance where the payload proves nothing new", () => {
    // The repo resolved.
    expect(
      githubRecovery(info({ authenticated: true, accounts: [], repo: { name_with_owner: "o/r" } })),
    ).toBeNull();
    // Another provider serves the workspace.
    expect(githubRecovery(info({ provider: "gitlab", accounts: [] }))).toBeNull();
  });

  it("claims nothing about sign-in for a host too old to list accounts", () => {
    const recovery = githubRecovery(info({ authenticated: true, accounts: null }))!;
    expect(recovery).toEqual({ kind: "unknown" });
    expect(githubRecoveryCopy(recovery).title).toBe("Can’t reach the upstream repo");
    expect(githubRecoveryCopy(recovery, { kind: "desktop", device: "this Mac" })).toEqual({
      title: "Can’t reach this repository",
      hint: "The session’s host couldn’t open this repository. Omnigent can’t load pull requests with this Mac’s GitHub account yet.",
    });
  });

  it("reads an explicit sign-out from an older host as not signed in or unchecked", () => {
    expect(githubRecovery(info({ accounts: null }))?.kind).toBe("not-signed-in-or-unchecked");
  });
});

describe("signInHostEvidence", () => {
  const pr = (url: string) => ({
    url,
    host: "",
    repository: "o/r",
    number: 1,
    relationship: "attached" as const,
  });

  it("uses the selected PR's host, then a host every tracked PR shares", () => {
    expect(
      signInHostEvidence(info({ selected_pr_url: "https://GHE.example.com/o/r/pull/1" })),
    ).toBe("ghe.example.com");
    expect(signInHostEvidence(info({ prs: [pr("https://ghe.example.com/o/r/pull/1")] }))).toBe(
      "ghe.example.com",
    );
  });

  it("never infers a host from accounts or from PRs on several hosts", () => {
    expect(
      signInHostEvidence(info({ accounts: [account("a", "error", "ghe.example.com")] })),
    ).toBeNull();
    expect(
      signInHostEvidence(
        info({
          prs: [pr("https://github.com/o/r/pull/1"), pr("https://ghe.example.com/o/r/pull/2")],
        }),
      ),
    ).toBeNull();
    expect(
      signInHostEvidence(info({ selected_pr_url: "http://ghe.example.com/o/r/pull/1" })),
    ).toBeNull();
  });

  it.each([
    ["a host too old to say why", {}],
    // gh isn't set up for the host, so the host read nothing and lists no account for it.
    [
      "a read the host refused for a host gh isn't set up for",
      { pr_read: "failed", pr_read_reason: "other" },
    ],
  ])("names the evidenced host in the sign-in command, from %s", (_case, read) => {
    const recovery = githubRecovery(
      info({ accounts: [], selected_pr_url: "https://ghe.example.com/o/r/pull/1", ...read }),
    )!;
    expect(githubRecoveryCopy(recovery).hint).toContain(
      "`gh auth login --hostname ghe.example.com`",
    );
  });
});

describe("githubSignInCommand", () => {
  it("names the host only when it isn't github.com", () => {
    expect(githubSignInCommand(null)).toBe("gh auth login");
    expect(githubSignInCommand("github.com")).toBe("gh auth login");
    expect(githubSignInCommand("ghe.example.com")).toBe("gh auth login --hostname ghe.example.com");
  });
});

describe("unsupportedRemoteRecovery", () => {
  it.each([
    ["3.host.example.com", "named-host-remote"],
    ["12.host.example.com", "named-host-remote"],
    ["0.host.example.com", "other-host-remote"],
    ["02.host.example.com", "other-host-remote"],
    ["devices.example.com", "other-host-remote"],
    ["git.example.com", "other-host-remote"],
  ])("classifies %s as %s", (host, kind) => {
    expect(unsupportedRemoteRecovery(host).kind).toBe(kind);
  });

  it("treats a missing or malformed host as unknown", () => {
    expect(unsupportedRemoteRecovery(undefined)).toEqual({ kind: "unknown-remote" });
    expect(unsupportedRemoteRecovery("not a host")).toEqual({ kind: "unknown-remote" });
  });
});

describe("githubRecoveryCopy on desktop", () => {
  const desktop = { kind: "desktop" as const, device: "this Mac" };
  const recoveries = [
    githubRecovery(info({ accounts: [] }))!,
    githubRecovery(info({ accounts: [account("a", "error")] }))!,
    githubRecovery(info({ authenticated: true, accounts: [account("a", "success")] }))!,
    githubRecovery(info({ authenticated: true, accounts: [] }))!,
    githubRecovery(info({ authenticated: true, accounts: null }))!,
    githubRecovery(info({ accounts: [], selected_pr_url: "https://ghe.example.com/o/r/pull/1" }))!,
  ];

  it("never sends desktop users to the host's GitHub CLI", () => {
    for (const recovery of recoveries) {
      const { title, hint } = githubRecoveryCopy(recovery, desktop);
      expect(`${title} ${hint}`, recovery.kind).not.toMatch(/gh auth|`/);
    }
  });

  it("says plainly what's wrong and that this Mac's account can't be used yet", () => {
    expect(githubRecoveryCopy(recoveries[0], desktop)).toEqual({
      title: "Can’t load this session’s pull requests",
      hint: "The GitHub CLI on the session’s host has no working sign-in, or Omnigent couldn’t check it. Omnigent can’t load pull requests with this Mac’s GitHub account yet.",
    });
  });

  it("keeps the host sign-in command on the web", () => {
    expect(githubRecoveryCopy(recoveries[0]).hint).toContain("`gh auth login`");
  });
});

describe("githubRecovery with the host's PR read outcome", () => {
  const signedIn = [account("octo", "success"), account("hubot", "success")];
  const failed = (reason: string, accounts: PullRequestAccount[] | null = signedIn) =>
    info({ accounts, pr_read: "failed", pr_read_reason: reason });

  it.each([
    ["not_found", "GitHub says this pull request doesn’t exist, or the account can’t see it."],
    ["forbidden", "GitHub refused this account access to this pull request."],
    ["sso_required", "This organization needs the account authorized for SSO."],
    ["ip_allow_list", "This organization’s IP allow list blocks the session’s host."],
    ["token_scopes", "The account’s token is missing a scope GitHub needs for this read."],
    ["other", "GitHub couldn’t open this pull request."],
  ])("reads %s as a refused read with its own copy and the account picker", (reason, copy) => {
    const recovery = githubRecovery(failed(reason));
    expect(recovery).toMatchObject({ kind: "read-failed", reason, canPickAccount: true });
    const text = githubRecoveryCopy(recovery!);
    expect(text).toEqual({
      title: "Couldn’t open this pull request",
      hint: `${copy} Check again, or pick another account.`,
    });
    expect(text.hint).not.toMatch(/may not have access|didn’t answer/);
  });

  it.each(["bad_credentials", "auth_required"])(
    "reads %s as a sign-in problem even when the cached listing says signed in",
    (reason) => {
      expect(githubRecovery(failed(reason))).toMatchObject({ kind: "sign-in-not-working" });
      expect(githubRecovery(failed(reason, []))).toEqual({
        kind: "not-signed-in-or-unchecked",
        signInHost: null,
      });
    },
  );

  it.each([
    ["timed_out", "GitHub didn’t answer the session’s host in time. Retrying."],
    ["rate_limited", "GitHub is rate limiting the session’s host. Retrying."],
    ["unavailable", "GitHub couldn’t be reached from the session’s host. Retrying."],
  ])("reads no answer for %s as retrying", (reason, copy) => {
    const recovery = githubRecovery(
      info({ accounts: signedIn, pr_read: "no_answer", pr_read_reason: reason }),
    );
    // Another account may answer, such as the one that worked before a switch.
    expect(recovery).toEqual({ kind: "read-no-answer", reason, canPickAccount: true });
    expect(githubRecoveryCopy(recovery!).hint).toBe(`${copy} Or pick another account.`);
  });

  it.each([
    ["two accounts", [account("octo", "success"), account("hubot", "success")], true],
    ["one account", [account("octo", "success")], false],
  ])("offers another account for a sign-in GitHub refused, with %s", (_case, accounts, pick) => {
    const recovery = githubRecovery(
      info({ accounts, pr_read: "failed", pr_read_reason: "bad_credentials" }),
    );
    expect(recovery).toMatchObject({ kind: "sign-in-not-working", canPickAccount: pick });
    for (const surface of [undefined, { kind: "desktop" as const, device: "this Mac" }]) {
      expect(githubRecoveryCopy(recovery!, surface).hint.endsWith("Or pick another account.")).toBe(
        pick,
      );
    }
  });

  it("reads an unknown reason as other or unavailable, and an unknown outcome as absent", () => {
    expect(githubRecovery(failed("<b>x</b>"))).toMatchObject({
      kind: "read-failed",
      reason: "other",
    });
    expect(
      githubRecovery(info({ accounts: signedIn, pr_read: "no_answer", pr_read_reason: "new" })),
    ).toEqual({ kind: "read-no-answer", reason: "unavailable", canPickAccount: true });
    expect(
      githubRecovery(info({ accounts: signedIn, pr_read: "later", pr_read_reason: "not_found" })),
    ).toMatchObject({ kind: "repo-check-failed" });
  });

  it("offers no picker with one account, and claims nothing for an answered read", () => {
    expect(githubRecovery(failed("not_found", [account("octo", "success")]))).toMatchObject({
      kind: "read-failed",
      canPickAccount: false,
    });
    expect(
      githubRecovery(
        info({
          authenticated: true,
          repo: { name_with_owner: "a/b", host: "github.com" },
          pr_read: "answered",
        }),
      ),
    ).toBeNull();
  });
});

describe("githubRecovery when gh auth status says the sign-in is broken", () => {
  const broken = [account("octo", "error")];

  it.each([
    ["failed", "other"],
    ["failed", "not_found"],
    ["no_answer", "unavailable"],
  ])("shows the sign-in state over a %s/%s PR read", (pr_read, pr_read_reason) => {
    expect(githubRecovery(info({ accounts: broken, pr_read, pr_read_reason }))).toMatchObject({
      kind: "sign-in-not-working",
    });
  });

  it("keeps the PR read's reason when the listing check itself got no answer", () => {
    expect(
      githubRecovery(
        info({
          accounts: broken,
          accounts_check: "failed",
          pr_read: "failed",
          pr_read_reason: "other",
        }),
      ),
    ).toMatchObject({ kind: "read-failed", reason: "other" });
  });
});
