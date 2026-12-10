import { describe, expect, it } from "vitest";
import { actionFailedMessage } from "./actionFailedToast";
import { ApiError } from "./sessionsApi";

describe("actionFailedMessage", () => {
  it("names a rate limit, from an error or a response", () => {
    expect(actionFailedMessage("pause the automation", new ApiError("Too many", 429, null))).toBe(
      "Couldn't pause the automation: rate limited. Try again shortly.",
    );
    expect(actionFailedMessage("sync the unread mark", new Response(null, { status: 429 }))).toBe(
      "Couldn't sync the unread mark: rate limited. Try again shortly.",
    );
  });

  it("says only what failed otherwise", () => {
    expect(actionFailedMessage("delete the automation", new ApiError("Boom", 500, null))).toBe(
      "Couldn't delete the automation.",
    );
    expect(actionFailedMessage("move the session to Docs", new TypeError("Failed to fetch"))).toBe(
      "Couldn't move the session to Docs.",
    );
  });
});
