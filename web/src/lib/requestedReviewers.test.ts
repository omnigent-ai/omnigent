// The people a user requested reviews from on this device, per organization: most recent
// first, people and teams apart, and each workspace user's own.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as HostModule from "@/lib/host";
import type * as IdentityModule from "@/lib/identity";

const state = vi.hoisted(() => ({
  user: "user-1" as string | null,
  server: "https://server-a.example.com" as string | null,
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => state.user,
}));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => state.server,
}));

import { renderHook } from "@testing-library/react";

import {
  MAX_REQUESTED_REVIEWERS,
  MAX_REMOVED_RECENT_REVIEWERS,
  recordRequestedReviewers,
  removeRecentReviewer,
  requestedReviewersOwner,
  resetRequestedReviewersForTests,
  useRemovedRecentReviewers,
  useRequestedReviewers,
} from "./requestedReviewers";

const APP = "https://github.com/acme/app/pull/1";
const WEB = "https://github.com/acme/web/pull/9";
const OTHER_ORG = "https://github.com/other/app/pull/1";
const user = (login: string) => ({ login, kind: "user" as const });

const removedFrom = (prUrl: string) =>
  renderHook(() => useRemovedRecentReviewers(prUrl)).result.current.map(
    ({ login, kind }) => `${kind}:${login}`,
  );

const listed = (prUrl: string) =>
  renderHook(() => useRequestedReviewers(prUrl)).result.current.map(
    ({ login, kind }) => `${kind}:${login}`,
  );

beforeEach(() => {
  window.localStorage.clear();
  state.user = "user-1";
  state.server = "https://server-a.example.com";
});

afterEach(() => {
  resetRequestedReviewersForTests();
});

describe("requested reviewers", () => {
  it("keeps the latest first, once each, across an organization's repositories", () => {
    const owner = requestedReviewersOwner();
    recordRequestedReviewers(APP, [user("ada"), user("bob")], owner);
    recordRequestedReviewers(WEB, [user("ADA"), { login: "core", kind: "team" }], owner);
    expect(listed(APP)).toEqual(["team:core", "user:ADA", "user:bob"]);
    expect(listed(OTHER_ORG)).toEqual([]);
  });

  it("keeps an organization's on a GitHub Enterprise host the app doesn't know by name", () => {
    const enterprise = "https://git.example.com/acme/app/pull/3";
    recordRequestedReviewers(enterprise, [user("ada")], requestedReviewersOwner());
    expect(listed("https://git.example.com/acme/web/pull/4")).toEqual(["user:ada"]);
    // Another host's same-named organization keeps its own.
    expect(listed(APP)).toEqual([]);
  });

  it(`keeps at most ${MAX_REQUESTED_REVIEWERS}`, () => {
    const owner = requestedReviewersOwner();
    for (let index = 0; index < MAX_REQUESTED_REVIEWERS + 5; index++) {
      recordRequestedReviewers(APP, [user(`person-${index}`)], owner);
    }
    expect(listed(APP)).toHaveLength(MAX_REQUESTED_REVIEWERS);
    expect(listed(APP)[0]).toBe(`user:person-${MAX_REQUESTED_REVIEWERS + 4}`);
  });

  it("keeps each workspace user's own, and nothing recorded after a switch of user", () => {
    const owner = requestedReviewersOwner();
    state.user = "user-2";
    recordRequestedReviewers(APP, [user("ada")], owner);
    expect(listed(APP)).toEqual([]);
    recordRequestedReviewers(APP, [user("bob")], requestedReviewersOwner());
    state.user = "user-1";
    expect(listed(APP)).toEqual([]);
  });

  it("keeps nothing without a user or a stable server", () => {
    state.user = null;
    recordRequestedReviewers(APP, [user("ada")], requestedReviewersOwner());
    state.user = "user-1";
    expect(listed(APP)).toEqual([]);
  });
});

describe("removing a reviewer from Recent", () => {
  it("forgets the request, or none, and keeps them out across the organization, without case", () => {
    const owner = requestedReviewersOwner();
    recordRequestedReviewers(
      APP,
      [user("ada"), user("bob"), { login: "bob", kind: "team" }],
      owner,
    );
    removeRecentReviewer(WEB, user("BOB"));
    // One never requested here, such as someone seen on other PRs, is kept out too.
    removeRecentReviewer(APP, user("review-bot"));
    // The team of the same name is someone else.
    expect(listed(APP)).toEqual(["team:bob", "user:ada"]);
    expect(removedFrom(APP)).toEqual(["user:review-bot", "user:BOB"]);
    expect(removedFrom(OTHER_ORG)).toEqual([]);
  });

  it("brings them back once the user requests a review from them again", () => {
    removeRecentReviewer(APP, user("ada"));
    removeRecentReviewer(APP, user("bob"));
    recordRequestedReviewers(WEB, [user("Ada")], requestedReviewersOwner());
    expect(listed(APP)).toEqual(["user:Ada"]);
    expect(removedFrom(APP)).toEqual(["user:bob"]);
  });

  it("keeps nothing signed out, and shows a user's own only to them", () => {
    state.user = null;
    removeRecentReviewer(APP, user("bob"));
    state.user = "user-1";
    expect(removedFrom(APP)).toEqual([]);
    removeRecentReviewer(APP, user("ada"));
    expect(removedFrom(APP)).toEqual(["user:ada"]);
    // Whether a switch of user keeps it is the shared list's, covered in deviceRecentList.
    state.user = "user-2";
    expect(removedFrom(APP)).toEqual([]);
  });

  it(`keeps at most ${MAX_REMOVED_RECENT_REVIEWERS}`, () => {
    for (let index = 0; index < MAX_REMOVED_RECENT_REVIEWERS + 3; index++) {
      removeRecentReviewer(APP, user(`person-${index}`));
    }
    expect(removedFrom(APP)).toHaveLength(MAX_REMOVED_RECENT_REVIEWERS);
    expect(removedFrom(APP)[0]).toBe(`user:person-${MAX_REMOVED_RECENT_REVIEWERS + 2}`);
  });
});
