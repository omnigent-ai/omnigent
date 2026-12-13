// The open PR's refresh choice: Standard by default, and only a known choice is read back.

import { afterEach, describe, expect, it } from "vitest";

import {
  PULL_REQUEST_REFRESH_STORAGE_KEY,
  pullRequestRefreshPreference,
} from "./pullRequestRefreshPreference";

afterEach(() => {
  window.localStorage.clear();
});

describe("pullRequestRefreshPreference", () => {
  it("is Standard until the user chooses, and keeps nothing stored for it", () => {
    expect(pullRequestRefreshPreference.read()).toBe("standard");
    pullRequestRefreshPreference.write("faster");
    expect(window.localStorage.getItem(PULL_REQUEST_REFRESH_STORAGE_KEY)).toBe("faster");
    expect(pullRequestRefreshPreference.read()).toBe("faster");
    pullRequestRefreshPreference.write("standard");
    expect(window.localStorage.getItem(PULL_REQUEST_REFRESH_STORAGE_KEY)).toBeNull();
  });

  it("reads an unknown stored value as Standard", () => {
    window.localStorage.setItem(PULL_REQUEST_REFRESH_STORAGE_KEY, "fastest");
    expect(pullRequestRefreshPreference.read()).toBe("standard");
  });
});
