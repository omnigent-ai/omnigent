import { describe, expect, it } from "vitest";

import shared from "../../../tests/fixtures/github_logins.json?raw";

import { looksLikeGitHubLogin } from "./githubLogin";

// The host checks the same cases in tests/test_github_login.py, so both sides agree.
const cases = JSON.parse(shared) as { accepted: string[]; rejected: string[] };

describe("looksLikeGitHubLogin", () => {
  it.each(cases.accepted)("accepts %j, as the host does", (login) => {
    expect(looksLikeGitHubLogin(login)).toBe(true);
  });

  it.each(cases.rejected)("refuses %j, as the host does", (login) => {
    expect(looksLikeGitHubLogin(login)).toBe(false);
  });
});
