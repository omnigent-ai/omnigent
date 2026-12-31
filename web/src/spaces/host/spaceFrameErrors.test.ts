import { describe, expect, it } from "vitest";

import {
  FRAME_ERROR_MAX_PER_MOUNT,
  FRAME_ERROR_THROTTLE_MS,
  createFrameErrorReporter,
  isFrameErrorReportFor,
  validFrameError,
} from "./spaceFrameErrors";
import { SPACE_REPORT_MESSAGE_TYPE, type SpaceFrameErrorCategory } from "../sdk/spaceProtocol";

describe("validFrameError", () => {
  it.each([
    ["script_error", "TypeError"],
    ["policy_blocked", "connect-src"],
    ["rpc_failed", "NOT_FOUND"],
    ["rpc_failed", "other"],
    ["revision_changed", "REVISION_CHANGED"],
    ["consent_declined", "sessions_read"],
    ["consent_declined", "tickets_read"],
    ["protocol_violations", "protocol_violations"],
  ])("accepts %s with its detail %s", (category, detail) => {
    expect(validFrameError(category, detail)).toEqual({ category, detail });
  });

  it("accepts connect_timeout only without a detail", () => {
    expect(validFrameError("connect_timeout", undefined)).toEqual({ category: "connect_timeout" });
    expect(validFrameError("connect_timeout", "late")).toBeNull();
  });

  it.each([
    ["an unknown category", "page_error", "Error"],
    ["a category that is not a string", 7, "Error"],
    ["the prototype's key", "toString", undefined],
    ["a detail outside the enum", "script_error", "Something broke at /app.js"],
    ["a detail for the wrong category", "script_error", "NOT_FOUND"],
    ["a missing detail where one is required", "script_error", undefined],
    ["a non-string detail", "script_error", 1],
    ["a blocked URI in place of a directive", "policy_blocked", "https://example.com/x"],
  ])("refuses %s", (_label, category, detail) => {
    expect(validFrameError(category, detail)).toBeNull();
  });
});

describe("isFrameErrorReportFor", () => {
  const mount = { frameId: "frame-1", nonce: "n-1" };

  it("matches a report carrying this mount's frame ID and nonce", () => {
    expect(
      isFrameErrorReportFor(
        { type: SPACE_REPORT_MESSAGE_TYPE, frameId: "frame-1", nonce: "n-1", category: "x" },
        mount,
      ),
    ).toBe(true);
  });

  it("does not match a report from another mount, or another message type", () => {
    expect(
      isFrameErrorReportFor(
        { type: SPACE_REPORT_MESSAGE_TYPE, frameId: "frame-1", nonce: "other" },
        mount,
      ),
    ).toBe(false);
    expect(
      isFrameErrorReportFor(
        { type: "omnigentSpace:hello", frameId: "frame-1", nonce: "n-1" },
        mount,
      ),
    ).toBe(false);
    expect(isFrameErrorReportFor(null, mount)).toBe(false);
  });
});

describe("createFrameErrorReporter", () => {
  function reporterAt(clock: { now: number }) {
    const sent: { category: SpaceFrameErrorCategory; detail?: string }[] = [];
    const reporter = createFrameErrorReporter({
      send: (report) => sent.push(report),
      now: () => clock.now,
    });
    return { reporter, sent };
  }

  it("sends a valid report and refuses an invalid one without counting it", () => {
    const clock = { now: 0 };
    const { reporter, sent } = reporterAt(clock);

    expect(reporter.report("script_error", "NotAName")).toBe(false);
    expect(reporter.report("script_error", "Error")).toBe(true);
    expect(sent).toEqual([{ category: "script_error", detail: "Error" }]);
  });

  it("sends one report per category and detail within the throttle window", () => {
    const clock = { now: 1_000 };
    const { reporter, sent } = reporterAt(clock);

    expect(reporter.report("script_error", "Error")).toBe(true);
    clock.now += FRAME_ERROR_THROTTLE_MS - 1;
    expect(reporter.report("script_error", "Error")).toBe(false);
    // A different detail is a different key.
    expect(reporter.report("script_error", "TypeError")).toBe(true);
    clock.now += 1;
    expect(reporter.report("script_error", "Error")).toBe(true);
    expect(sent).toHaveLength(3);
  });

  it("stops after the per-mount maximum, whatever the keys", () => {
    const clock = { now: 0 };
    const { reporter, sent } = reporterAt(clock);
    const details = ["Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError", "other"];

    for (let round = 0; round < 10; round += 1) {
      for (const detail of details) reporter.report("script_error", detail);
      clock.now += FRAME_ERROR_THROTTLE_MS;
    }

    expect(sent).toHaveLength(FRAME_ERROR_MAX_PER_MOUNT);
  });

  it("starts afresh with each mount's own reporter", () => {
    const clock = { now: 0 };
    const first = reporterAt(clock);
    const second = reporterAt(clock);

    expect(first.reporter.report("connect_timeout")).toBe(true);
    expect(second.reporter.report("connect_timeout")).toBe(true);
  });
});
