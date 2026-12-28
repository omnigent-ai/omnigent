// The browser's stored Allow for a space's session and ticket reads: which scopes it covers, and
// that storage failures read as "not remembered".

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  type SpaceConsentScope,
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
  ownsSpace: false,
  capabilities: ["data.read", "sessions.read"],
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

  it("asks again for another revision unless the viewer owns the space", () => {
    rememberSpaceConsent(scope({ ownsSpace: true }));
    expect(isSpaceConsentRemembered(scope({ revisionId: "revision-2" }))).toBe(false);
    expect(isSpaceConsentRemembered(scope({ revisionId: "revision-2", ownsSpace: true }))).toBe(
      true,
    );
  });

  it("asks again when the owner's new revision asks for a capability the Allow did not cover", () => {
    rememberSpaceConsent(scope({ ownsSpace: true }));
    const next = { revisionId: "revision-2", ownsSpace: true };
    // The same or fewer capabilities keep the Allow.
    expect(isSpaceConsentRemembered(scope(next))).toBe(true);
    expect(isSpaceConsentRemembered(scope({ ...next, capabilities: ["sessions.read"] }))).toBe(
      true,
    );
    // One more does not, even in the owner's own space.
    expect(
      isSpaceConsentRemembered(
        scope({ ...next, capabilities: ["data.read", "data.write", "sessions.read"] }),
      ),
    ).toBe(false);
  });

  it("asks once more for an owner's Allow stored before capabilities were recorded", () => {
    window.localStorage.setItem(
      "omnigent.spaces.consent.v1",
      JSON.stringify({
        [JSON.stringify(["sessions", "viewer@example.com", "space-1", null])]: {
          revisionId: "revision-1",
          at: 1,
        },
      }),
    );
    expect(isSpaceConsentRemembered(scope())).toBe(true);
    expect(isSpaceConsentRemembered(scope({ revisionId: "revision-2", ownsSpace: true }))).toBe(
      false,
    );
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

  it("forgets a space's Allow in every project", () => {
    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-2" }));
    rememberSpaceConsent(SCOPE);
    rememberSpaceConsent(scope({ kind: "tickets", projectId: "project-3" }));
    expect(hasRememberedSpaceConsent("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(true);
    expect(forgetSpaceConsentEverywhere("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(true);
    // Both projects go; the sessions Allow stays.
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

  it("drops every remembered Allow when storage refuses to write the smaller map", () => {
    rememberSpaceConsent(SCOPE);
    rememberSpaceConsent(scope({ spaceId: "another-space" }));
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });

    expect(forgetSpaceConsentEverywhere("sessions", SCOPE.viewerId, SCOPE.spaceId)).toBe(true);
    vi.restoreAllMocks();
    expect(isSpaceConsentRemembered(SCOPE)).toBe(false);
    expect(isSpaceConsentRemembered(scope({ spaceId: "another-space" }))).toBe(false);
  });

  it("stops using an Allow in this tab when storage refuses any change, until allowed again", () => {
    const first = scope({ kind: "tickets", projectId: "project-1" });
    const second = scope({ kind: "tickets", projectId: "project-2" });
    rememberSpaceConsent(first);
    rememberSpaceConsent(second);
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const removeItem = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("blocked");
    });

    expect(forgetSpaceConsentEverywhere("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(false);
    expect(isSpaceConsentRemembered(first)).toBe(false);
    expect(isSpaceConsentRemembered(second)).toBe(false);
    expect(hasRememberedSpaceConsent("tickets", SCOPE.viewerId, SCOPE.spaceId)).toBe(false);

    // Allowing one project again while storage still refuses brings back neither.
    rememberSpaceConsent(first);
    expect(isSpaceConsentRemembered(first)).toBe(false);
    expect(isSpaceConsentRemembered(second)).toBe(false);

    // Once storage works, only the project allowed again is remembered.
    setItem.mockRestore();
    removeItem.mockRestore();
    rememberSpaceConsent(first);
    expect(isSpaceConsentRemembered(first)).toBe(true);
    expect(isSpaceConsentRemembered(second)).toBe(false);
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
