// The message an action with no failure UI of its own shows when its change didn't go through.
import { describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { actionFailedMessage, showActionFailed } from "./actionFailedToast";
import { ApiError } from "./sessionsApi";

vi.mock("sonner", () => ({ toast: vi.fn(() => "toast") }));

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

  it("shows one toast for repeats of one failure, as from a bulk action", () => {
    const refused = new Response(null, { status: 429 });
    showActionFailed("sync the read mark", refused);
    showActionFailed("sync the read mark", refused);
    showActionFailed("delete the automation", new ApiError("Boom", 500, null));

    const ids = vi.mocked(toast).mock.calls.map(([, opts]) => (opts as { id?: string }).id);
    expect(ids[0]).toBe(ids[1]);
    expect(new Set(ids).size).toBe(2);
  });
});
