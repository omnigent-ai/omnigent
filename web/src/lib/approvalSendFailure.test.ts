import { afterEach, describe, expect, it, vi } from "vitest";

import { approvalSendFailureReason } from "./approvalSendFailure";
import { ApiError } from "./sessionsApi";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("approvalSendFailureReason", () => {
  it("reads a 403 as a read-only viewer", () => {
    expect(approvalSendFailureReason(new ApiError("forbidden", 403, null))).toBe("forbidden");
  });

  it("reads other HTTP errors as a plain failure", () => {
    expect(approvalSendFailureReason(new ApiError("boom", 500, null))).toBe("failed");
    expect(approvalSendFailureReason(new ApiError("gone", 404, null))).toBe("failed");
  });

  it("reads a network error as offline", () => {
    expect(approvalSendFailureReason(new TypeError("Failed to fetch"))).toBe("offline");
  });

  it("reads any failure while the browser reports offline as offline", () => {
    vi.spyOn(navigator, "onLine", "get").mockReturnValue(false);
    expect(approvalSendFailureReason(new Error("aborted"))).toBe("offline");
  });

  it("reads anything else as a plain failure", () => {
    expect(approvalSendFailureReason(new Error("unexpected"))).toBe("failed");
  });
});
