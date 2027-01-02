// How a failed send reads, including a 429's calm "not sent" text with or without a wait.
import { describe, expect, it } from "vitest";
import { describeSendFailure } from "./sendFailure";
import { ApiError } from "./sessionsApi";

describe("describeSendFailure", () => {
  it.each([
    [10_000, "Try again in 10s."],
    [1_500, "Try again in 2s."],
    [60_000, "Try again in 1m."],
    [125_000, "Try again in 2m 5s."],
  ])("names a %i ms Retry-After wait on a throttled send", (retryAfterMs, next) => {
    const error = new ApiError("Too many requests", 429, "rate_limited", retryAfterMs);
    expect(describeSendFailure(error)).toEqual({
      message: `Rate limited: not sent. ${next}`,
      code: "rate_limited",
      throttled: true,
    });
  });

  it.each([null, 0])("promises no wait when a 429's Retry-After is %s", (retryAfterMs) => {
    const error = new ApiError(
      "Too many requests. Please wait a moment and try again.",
      429,
      null,
      retryAfterMs,
    );
    expect(describeSendFailure(error)).toEqual({
      message: "Rate limited: not sent. Try again shortly.",
      code: "",
      throttled: true,
    });
  });

  it("leaves other failures unthrottled", () => {
    const error = new ApiError("Session not found", 404, "not_found");
    expect(describeSendFailure(error)).toEqual({ message: "Session not found", code: "not_found" });
  });

  function runnerRefusal(sessionError: unknown): ApiError {
    return new ApiError(
      "Runner rejected the message: runner_credentials_unavailable: no token",
      503,
      "runner_unavailable",
      null,
      null,
      null,
      { errorFields: { session_error: sessionError } },
    );
  }

  it("reads as the failure the session recorded when session_error is well formed", () => {
    const recorded = {
      code: "runner_rejected_event",
      message: "runner_credentials_unavailable: no token",
      title: "The host couldn't get workspace credentials, so this turn didn't start.",
      cause: "",
      remediation: "Check the host's workspace sign-in, then send the message again.",
    };
    expect(describeSendFailure(runnerRefusal(recorded))).toEqual({
      message: recorded.message,
      code: recorded.code,
      recorded: { ...recorded, cause: undefined },
    });
  });

  it.each([null, "runner_rejected_event", { code: "runner_rejected_event" }, { message: "x" }])(
    "keeps the runner_unavailable reading when session_error is %j",
    (sessionError) => {
      expect(describeSendFailure(runnerRefusal(sessionError))).toEqual({
        message: "Runner rejected the message: runner_credentials_unavailable: no token",
        code: "runner_unavailable",
      });
    },
  );
});
