// @vitest-environment node
import { describe, expect, it } from "vitest";

import { normalizePullRequestInfo as normalizeClassic } from "@/hooks/usePullRequests";
import { normalizePullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";

import { type SignedOutAccountAuth, withSignedOutAccountGated } from "./signedOutAccount";

const AUTH: SignedOutAccountAuth & Record<string, unknown> = {
  authenticated: true,
  hint: null,
  cli: { name: "gh", available: true },
  accounts: [{ login: "work", active: true, state: "success", host: "github.com" }],
  selected_account: "gone",
};

describe("withSignedOutAccountGated", () => {
  it("takes a signed-out choice out of every selected_account and keeps it for recovery", () => {
    const gated = withSignedOutAccountGated({
      selected_account: "gone",
      selected_account_signed_in: false,
      auth: { ...AUTH, selected_account_signed_in: false },
    });

    expect(gated.selected_account).toBeNull();
    expect(gated.auth.selected_account).toBeNull();
    expect(gated.auth.unavailable_account).toBe("gone");
    expect(gated.auth.selected_account_signed_in).toBe(false);
    // Applying it again changes nothing, as a re-normalized cache entry is.
    expect(withSignedOutAccountGated(gated)).toEqual(gated);
  });

  it("gates on the top-level flag too, as older payload shapes carry it", () => {
    const gated = withSignedOutAccountGated({
      selected_account: "gone",
      selected_account_signed_in: false,
      auth: AUTH,
    });

    expect(gated.auth.selected_account).toBeNull();
    expect(gated.auth.unavailable_account).toBe("gone");
  });

  it("leaves a signed-in choice, or one the host doesn't flag, as it is", () => {
    const signedIn = { selected_account: "work", auth: { ...AUTH, selected_account: "work" } };
    expect(withSignedOutAccountGated(signedIn)).toBe(signedIn);
    const flaggedIn = { auth: { ...AUTH, selected_account_signed_in: true } };
    expect(withSignedOutAccountGated(flaggedIn)).toBe(flaggedIn);
  });
});

describe.each([
  ["the new page's", normalizePullRequestInfo],
  ["the classic panel's", normalizeClassic],
])("%s normalizer", (_name, normalize) => {
  it("hands no consumer a signed-out choice", () => {
    const info = normalize({
      object: "session.github.info",
      available: true,
      selected_account: "gone",
      selected_account_signed_in: false,
      auth: { ...AUTH, selected_account_signed_in: false },
    } as Parameters<typeof normalize>[0]);

    expect(info.selected_account).toBeNull();
    expect(info.auth.selected_account).toBeNull();
    expect(info.auth.unavailable_account).toBe("gone");
  });
});
