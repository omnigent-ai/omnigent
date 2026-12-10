// The browser's stored Allow for a space's session and ticket reads: which scopes it covers, and
// that storage failures read as "not remembered".

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  type SpaceConsentScope,
  forgetSpaceConsent,
  forgetSpaceConsentEverywhere,
  hasRememberedSpaceConsent,
  isSpaceConsentRemembered,
  rememberSpaceConsent,
} from "./spaceConsentStore";

const SCOPE: SpaceConsentScope = {
  kind: "sessions",
  viewerId: "viewer@example.com",
  spaceId: "space-1",
  revisionId: "revision-1",
  publishedByViewer: false,
};

function scope(overrides: Partial<SpaceConsentScope> = {}): SpaceConsentScope {
  return { ...SCOPE, ...overrides };
}

describe("space consent store", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    window.localStorage.clear();
  });

  it("remembers an Allow for the same revision", () => {
    expect(isSpaceConsentRemembered(SCOPE)).toBe(false);
    rememberSpaceConsent(SCOPE);
    expect(isSpaceConsentRemembered(SCOPE)).toBe(true);
  });

  it("asks again for another revision unless the viewer published it", () => {
    rememberSpaceConsent(SCOPE);
    expect(isSpaceConsentRemembered(scope({ revisionId: "revision-2" }))).toBe(false);
    expect(
      isSpaceConsentRemembered(scope({ revisionId: "revision-2", publishedByViewer: true })),
    ).toBe(true);
  });

  it("keeps kinds, viewers, spaces and projects apart", () => {
    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-1" }));
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-2" }))).toBe(
      false,
    );
    expect(
      isSpaceConsentRemembered(
        scope({ kind: "tickets", projectId: "project-1", viewerId: "other" }),
      ),
    ).toBe(false);
    expect(
      isSpaceConsentRemembered(
        scope({ kind: "tickets", projectId: "project-1", spaceId: "another-space" }),
      ),
    ).toBe(false);
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: undefined }))).toBe(false);
    expect(isSpaceConsentRemembered(scope({ kind: "sessions" }))).toBe(false);
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-1" }))).toBe(true);
  });

  it("does not confuse ids that contain separators", () => {
    rememberSpaceConsent(scope({ spaceId: "a|b", viewerId: "c" }));
    expect(isSpaceConsentRemembered(scope({ spaceId: "a", viewerId: "b|c" }))).toBe(false);
  });

  it("forgets one scope, or a space's every project", () => {
    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-1" }));
    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-2" }));
    rememberSpaceConsent(SCOPE);

    forgetSpaceConsent(scope({ kind: "tickets", projectId: "project-1" }));
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-1" }))).toBe(
      false,
    );
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-2" }))).toBe(true);

    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-3" }));
    expect(hasRememberedSpaceConsent("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(true);
    forgetSpaceConsentEverywhere("tickets", SCOPE.viewerId, SCOPE.spaceId);
    // Both remaining projects go; the sessions Allow stays.
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-2" }))).toBe(
      false,
    );
    expect(isSpaceConsentRemembered(scope({ kind: "tickets", projectId: "project-3" }))).toBe(
      false,
    );
    expect(hasRememberedSpaceConsent("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(false);
    expect(isSpaceConsentRemembered(SCOPE)).toBe(true);
  });

  it("treats malformed stored data as not remembered and does not throw", () => {
    window.localStorage.setItem("omnigent.spaces.consent.v1", "{not json");
    expect(isSpaceConsentRemembered(SCOPE)).toBe(false);
    expect(hasRememberedSpaceConsent("sessions", SCOPE.viewerId, SCOPE.spaceId)).toBe(false);
    // The next Allow replaces the unreadable value, so remembering works again.
    expect(() => rememberSpaceConsent(SCOPE)).not.toThrow();
    expect(isSpaceConsentRemembered(SCOPE)).toBe(true);
  });

  it("ignores entries of the wrong shape", () => {
    rememberSpaceConsent(SCOPE);
    const stored = JSON.parse(window.localStorage.getItem("omnigent.spaces.consent.v1") ?? "{}");
    const [key] = Object.keys(stored);
    window.localStorage.setItem(
      "omnigent.spaces.consent.v1",
      JSON.stringify({ [key]: { revisionId: 7, at: 1 } }),
    );
    expect(isSpaceConsentRemembered(SCOPE)).toBe(false);
  });

  it("treats a throwing localStorage as not remembered and never throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(isSpaceConsentRemembered(SCOPE)).toBe(false);
    expect(() => rememberSpaceConsent(SCOPE)).not.toThrow();
    expect(() => forgetSpaceConsent(SCOPE)).not.toThrow();
    expect(() =>
      forgetSpaceConsentEverywhere("sessions", SCOPE.viewerId, SCOPE.spaceId),
    ).not.toThrow();
    expect(hasRememberedSpaceConsent("sessions", SCOPE.viewerId, SCOPE.spaceId)).toBe(false);
  });

  it("drops the oldest entries past the cap", () => {
    const now = vi.spyOn(Date, "now");
    for (let index = 0; index < 201; index += 1) {
      now.mockReturnValue(1_000 + index);
      rememberSpaceConsent(scope({ spaceId: `space-${index}` }));
    }
    expect(isSpaceConsentRemembered(scope({ spaceId: "space-0" }))).toBe(false);
    expect(isSpaceConsentRemembered(scope({ spaceId: "space-1" }))).toBe(true);
    expect(isSpaceConsentRemembered(scope({ spaceId: "space-200" }))).toBe(true);
  });
});
