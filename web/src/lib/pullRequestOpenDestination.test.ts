import { afterEach, describe, expect, it } from "vitest";

import {
  PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY,
  pullRequestOpenIntentPreference,
  resolvePullRequestOpenDestination,
} from "./pullRequestOpenDestination";

const BOTH = new Set(["omnigent", "github"] as const);
const GITHUB_ONLY = new Set(["github"] as const);

afterEach(() => window.localStorage.removeItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY));

describe("resolvePullRequestOpenDestination", () => {
  it("follows the policy on Automatic, and a choice over it", () => {
    for (const automatic of ["omnigent", "github"] as const) {
      expect(
        resolvePullRequestOpenDestination({ intent: "automatic", automatic, available: BOTH }),
      ).toBe(automatic);
      expect(
        resolvePullRequestOpenDestination({ intent: "github", automatic, available: BOTH }),
      ).toBe("github");
      expect(
        resolvePullRequestOpenDestination({ intent: "omnigent", automatic, available: BOTH }),
      ).toBe("omnigent");
    }
  });

  it("opens on the code host where the chosen place can't show it", () => {
    expect(
      resolvePullRequestOpenDestination({
        intent: "omnigent",
        automatic: "omnigent",
        available: GITHUB_ONLY,
      }),
    ).toBe("github");
  });
});

describe("pullRequestOpenIntentPreference", () => {
  it("stores a choice, keeps nothing for Automatic, and reads an unknown value as Automatic", () => {
    expect(pullRequestOpenIntentPreference.read()).toBe("automatic");
    pullRequestOpenIntentPreference.write("github");
    expect(window.localStorage.getItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY)).toBe("github");
    pullRequestOpenIntentPreference.write("automatic");
    expect(window.localStorage.getItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY)).toBeNull();
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "elsewhere");
    expect(pullRequestOpenIntentPreference.read()).toBe("automatic");
  });
});
