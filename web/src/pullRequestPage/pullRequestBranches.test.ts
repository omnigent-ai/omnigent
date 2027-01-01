import { describe, expect, it } from "vitest";

import { pullRequestBranchLabels, UNKNOWN_BASE_BRANCH } from "./pullRequestBranches";

describe("pullRequestBranchLabels", () => {
  it("names the base and head, and copies the head branch's name", () => {
    expect(
      pullRequestBranchLabels({
        repository: "acme/app",
        headRef: "feature/login",
        baseRef: "main",
        headRepositoryUrl: "https://github.com/acme/app",
      }),
    ).toEqual({ base: "main", baseKnown: true, head: "feature/login", headName: "feature/login" });
  });

  it("names a fork's head as owner:branch, but copies only the branch", () => {
    expect(
      pullRequestBranchLabels({
        repository: "acme/app",
        headRef: "fix-login",
        baseRef: "main",
        headRepositoryUrl: "https://github.com/alice/app-fork",
      }),
    ).toMatchObject({ head: "alice:fix-login", headName: "fix-login" });
  });

  it("treats an owner spelled in another case as the same repository's", () => {
    expect(
      pullRequestBranchLabels({
        repository: "Acme/app",
        headRef: "fix",
        headRepositoryUrl: "https://ghe.example.com/acme/app",
      })?.head,
    ).toBe("fix");
  });

  it("shows the head branch alone when its repository is unknown or deleted", () => {
    for (const headRepositoryUrl of [undefined, null, "not a url"]) {
      expect(
        pullRequestBranchLabels({ repository: "acme/app", headRef: "fix", headRepositoryUrl })
          ?.head,
      ).toBe("fix");
    }
  });

  it("stands in for a base that isn't known yet, and has no labels without a head", () => {
    expect(pullRequestBranchLabels({ repository: "acme/app", headRef: "fix" })).toMatchObject({
      base: UNKNOWN_BASE_BRANCH,
      baseKnown: false,
    });
    expect(
      pullRequestBranchLabels({ repository: "acme/app", headRef: "", baseRef: "main" }),
    ).toBeNull();
  });
});
