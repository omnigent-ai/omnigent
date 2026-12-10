import { describe, expect, it } from "vitest";

import { githubAvatarUrl } from "./githubAvatar";

describe("githubAvatarUrl", () => {
  it("reads GitHub's public picture only for github.com logins", () => {
    expect(githubAvatarUrl("ada-l", "github.com")).toBe(
      "https://avatars.githubusercontent.com/ada-l?s=64",
    );
    expect(githubAvatarUrl("ada", "github.example.com")).toBeUndefined();
    expect(githubAvatarUrl("ada", null)).toBeUndefined();
    expect(githubAvatarUrl("renovate[bot]", "github.com")).toBeUndefined();
    expect(githubAvatarUrl("org/team", "github.com")).toBeUndefined();
  });
});
