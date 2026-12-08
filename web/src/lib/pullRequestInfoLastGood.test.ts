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
// What a poll whose gh sign-in check failed answers: no PR, not signed in, no accounts.
const uncheckedSignIn = answer({
  pr: null,
  dispatched_at: 2_000,
  auth: { authenticated: false, hint: null, cli: null, accounts: [], selected_account: null },
});

describe("pullRequestInfoKeptThroughFailedCheck", () => {
  it("keeps the last good answer, marked, through a poll that couldn't check the sign-in", () => {
    const shown = pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, URL, 2_000);

    expect(shown).toEqual({ ...good, kept_after_failed_check: true });
    // Still as old as the answer it is, so it ages and reads as stale.
    expect(shown.dispatched_at).toBe(1_000);
  });

  it("keeps the account of a PR that answered without one", () => {
    const noAccount = answer({
      pr: { url: URL, title: "Renamed" } as PullRequestInfo["pr"],
      dispatched_at: 2_000,
      auth: { authenticated: true, hint: null, cli: null, accounts: [], selected_account: null },
    });

    const shown = pullRequestInfoKeptThroughFailedCheck(noAccount, good, URL, 2_000);

    expect(shown.pr?.title).toBe("Renamed");
    expect(shown.auth?.selected_account).toBe("octo");
    expect(shown.auth?.accounts).toEqual([ACCOUNT]);
    expect(shown.kept_after_failed_check).toBeUndefined();
  });

  it("shows the new answer once the last good one is too old", () => {
    const now = 1_000 + PULL_REQUEST_LAST_GOOD_MS + 1;

    expect(pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, URL, now)).toBe(
      uncheckedSignIn,
    );
  });

  it.each([
    [
      "an account gh reports as failing",
      answer({
        pr: null,
        auth: {
          authenticated: false,
          hint: null,
          cli: null,
          accounts: [{ ...ACCOUNT, state: "error" }],
          selected_account: "octo",
        },
      }),
    ],
    ["another code host", answer({ ...uncheckedSignIn, provider: "gitlab" })],
  ])("lets a real answer win: %s", (_case, next) => {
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
  it("marks a kept answer with its own age and couldn't refresh", () => {
    const kept = pullRequestInfoKeptThroughFailedCheck(uncheckedSignIn, good, URL, 2_000);
    const read = { data: kept, dataUpdatedAt: 2_000, isFetching: false, isError: false };

    const label = freshnessLabel(
      pullRequestFreshness([pullRequestInfoFreshnessSource(read)]),
      1_000 + 3 * 60_000,
    );

    expect(label?.text).toBe("Updated 3 min ago");
    expect(label?.status).toBe("couldn't refresh");
  });

  it("shows no mark for this run's own answer", () => {
    const read = { data: good, dataUpdatedAt: 1_000, isFetching: false, isError: false };

    expect(pullRequestFreshness([pullRequestInfoFreshnessSource(read)])).toBeNull();
  });
});
