import { describe, expect, it } from "vitest";

import type { PullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";

import { freshnessLabel, pullRequestFreshness } from "./pullRequestFreshness";
import {
  PULL_REQUEST_LAST_GOOD_MS,
  pullRequestInfoFreshnessSource,
  pullRequestInfoKeptThroughFailedCheck,
} from "./pullRequestInfoLastGood";

const URL = "https://github.example.com/example/repo/pull/7";
const ACCOUNT = { login: "octo", active: true, state: "success", host: "github.example.com" };
const SIGNED_OUT_AUTH = {
  authenticated: false,
  hint: null,
  cli: null,
  accounts: [],
  selected_account: null,
};

function answer(fields: Partial<PullRequestInfo>): PullRequestInfo {
  return {
    object: "session.github.info",
    available: true,
    provider: "github",
    dispatched_at: 1_000,
    ...fields,
  } as PullRequestInfo;
}

const good = answer({
  pr: { url: URL, title: "Example change" } as PullRequestInfo["pr"],
  auth: {
    authenticated: true,
    hint: null,
    cli: null,
    accounts: [ACCOUNT],
    selected_account: "octo",
  },
});
// What a poll answers when the host's gh sign-in check gave no answer: no PR, no accounts,
// and the host's word that the check failed.
const uncheckedSignIn = answer({
  pr: null,
  dispatched_at: 2_000,
  accounts_check: "failed",
  auth: SIGNED_OUT_AUTH,
});
// A poll with the PR but no account, its check having given no answer.
function prWithoutAccount(dispatchedAt: number, authenticated = true): PullRequestInfo {
  return answer({
    pr: { url: URL, title: "Renamed" } as PullRequestInfo["pr"],
    dispatched_at: dispatchedAt,
    accounts_check: "failed",
    auth: { ...SIGNED_OUT_AUTH, authenticated },
  });
}
// A poll with the PR and the account the host kept from its last good listing, at 1 s.
function prWithHostKeptAccount(dispatchedAt: number): PullRequestInfo {
  return answer({
    pr: { url: URL, title: "Renamed" } as PullRequestInfo["pr"],
    dispatched_at: dispatchedAt,
    accounts_check: "failed",
    accounts_checked_at: 1,
    auth: good.auth,
  });
}

describe("pullRequestInfoKeptThroughFailedCheck", () => {
  it("keeps the last good answer, marked, through a poll whose check gave no answer", () => {
    const shown = pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, URL, 2_000);

    expect(shown).toEqual({
      ...good,
      kept_after_failed_check: true,
      last_good_at: 1_000,
      accounts_good_at: 1_000,
    });
  });

  it("shows a sign-out within one poll: the host never reports one as a failed check", () => {
    const signedOut = answer({ pr: null, dispatched_at: 2_000, auth: SIGNED_OUT_AUTH });

    expect(pullRequestInfoKeptThroughFailedCheck(signedOut, good, URL, 2_000)).toBe(signedOut);
  });

  it.each([true, false])(
    "keeps the account and sign-in of a PR that answered without one, unmarked (signed in: %s)",
    (authenticated) => {
      const shown = pullRequestInfoKeptThroughFailedCheck(
        prWithoutAccount(2_000, authenticated),
        good,
        URL,
        2_000,
      );

      expect(shown.pr?.title).toBe("Renamed");
      expect(shown.auth?.authenticated).toBe(true);
      expect(shown.authenticated).toBe(true);
      expect(shown.auth?.selected_account).toBe("octo");
      expect(shown.auth?.accounts).toEqual([ACCOUNT]);
      // Its details are this poll's own, so it carries no stale mark, only its accounts' age.
      expect(shown.kept_after_failed_check).toBeUndefined();
      expect(shown.last_good_at).toBeUndefined();
      expect(shown.accounts_good_at).toBe(1_000);
    },
  );

  it.each([
    ["the PR but no account", (at: number) => prWithoutAccount(at)],
    ["the account the host kept", prWithHostKeptAccount],
    ["no PR", (at: number) => ({ ...uncheckedSignIn, dispatched_at: at })],
  ])("measures a run of failed polls from the last good answer: %s", (_case, poll) => {
    let shown = good;
    let now = 1_000;
    // A poll every 30 s, each kept from the one before it.
    while (now + 30_000 <= 1_000 + PULL_REQUEST_LAST_GOOD_MS) {
      now += 30_000;
      shown = pullRequestInfoKeptThroughFailedCheck(poll(now), shown, URL, now);
      expect(shown.accounts_good_at).toBe(1_000);
      expect(shown.auth?.selected_account).toBe("octo");
    }

    now += 30_000;
    const past = poll(now);
    expect(pullRequestInfoKeptThroughFailedCheck(past, shown, URL, now)).toBe(past);
  });

  it("doesn't renew the limit on a poll that answers with the account the host kept", () => {
    // 9 min 30 s after the good answer, the host still names the account it listed then.
    const nineAndAHalf = 1_000 + 9.5 * 60_000;
    const hostKept = pullRequestInfoKeptThroughFailedCheck(
      prWithHostKeptAccount(nineAndAHalf),
      good,
      URL,
      nineAndAHalf,
    );
    expect(hostKept.accounts_good_at).toBe(1_000);

    // Once the host drops it, the page doesn't keep it past 10 minutes from the good answer.
    const tenAndABit = 1_000 + PULL_REQUEST_LAST_GOOD_MS + 1_000;
    const dropped = prWithoutAccount(tenAndABit);
    expect(pullRequestInfoKeptThroughFailedCheck(dropped, hostKept, URL, tenAndABit)).toBe(dropped);
  });

  it("measures from the host's own listing when it's older than the page's good answer", () => {
    const listedLongAgo = { ...prWithHostKeptAccount(2_000), accounts_checked_at: -700 };

    expect(pullRequestInfoKeptThroughFailedCheck(listedLongAgo, good, URL, 2_000)).toBe(
      listedLongAgo,
    );
  });

  it("drops the batch snapshot a kept answer followed, so its row keeps polling", () => {
    const followed = { ...good, followed_snapshot: "snapshot-1" };

    const kept = pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, followed, URL, 2_000);
    const accountsOnly = pullRequestInfoKeptThroughFailedCheck(
      { ...prWithoutAccount(2_000), followed_snapshot: "snapshot-2" },
      followed,
      URL,
      2_000,
    );

    expect(kept.followed_snapshot).toBeUndefined();
    expect(accountsOnly.followed_snapshot).toBeUndefined();
  });

  it.each([
    [
      "an account gh reports as failing",
      answer({
        pr: null,
        auth: { ...SIGNED_OUT_AUTH, accounts: [{ ...ACCOUNT, state: "error" }] },
      }),
    ],
    [
      "an older host that sends no check",
      answer({ ...uncheckedSignIn, accounts_check: undefined }),
    ],
  ])("lets an answer without the host's failed check win: %s", (_case, next) => {
    expect(pullRequestInfoKeptThroughFailedCheck(next, good, URL, 2_000)).toBe(next);
  });

  it("keeps nothing for a PR that never answered well, or another PR's answer", () => {
    expect(pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, undefined, URL, 2_000)).toBe(
      uncheckedSignIn,
    );
    expect(pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, `${URL}0`, 2_000)).toBe(
      uncheckedSignIn,
    );
  });
});

describe("pullRequestInfoFreshnessSource", () => {
  it("marks a kept answer with its last good age and couldn't refresh", () => {
    const kept = pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, URL, 2_000);
    const read = { data: kept, dataUpdatedAt: 2_000, isFetching: false, isError: false };

    const label = freshnessLabel(
      pullRequestFreshness([pullRequestInfoFreshnessSource(read)]),
      1_000 + 3 * 60_000,
    );

    expect(label?.text).toBe("Updated 3 min ago");
    expect(label?.status).toBe("couldn't refresh");
  });

  it("shows no mark when only the accounts were kept: the details are this poll's", () => {
    const accountsOnly = pullRequestInfoKeptThroughFailedCheck(
      prWithoutAccount(2_000),
      good,
      URL,
      2_000,
    );
    const read = { data: accountsOnly, dataUpdatedAt: 2_000, isFetching: false, isError: false };

    expect(pullRequestFreshness([pullRequestInfoFreshnessSource(read)])).toBeNull();
  });

  it("shows no mark for this run's own answer", () => {
    const read = { data: good, dataUpdatedAt: 1_000, isFetching: false, isError: false };

    expect(pullRequestFreshness([pullRequestInfoFreshnessSource(read)])).toBeNull();
  });
});
