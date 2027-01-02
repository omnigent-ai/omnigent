import { formatDuration } from "./relativeTime";
import { ApiError } from "./sessionsApi";

// Mirrors the server's ErrorCode.RUNNER_UNAVAILABLE (omnigent/errors.py) —
// the 503 returned by POST /events when a host-bound runner never connects
// within the connect-grace + relaunch window.
const RUNNER_UNAVAILABLE_CODE = "runner_unavailable";

// Replace only the server's no-context fallback; preserve phase-specific detail.
const RUNNER_UNAVAILABLE_TERSE_MESSAGE = "No runner bound for session";

/** The failure a refused send recorded on its session, e.g. a runner's refusal. */
export interface RecordedSendFailure {
  code: string;
  message: string;
  title?: string;
  cause?: string;
  remediation?: string;
}

function recordedSendFailure(err: ApiError): RecordedSendFailure | null {
  const recorded = err.errorFields.session_error;
  if (recorded === null || typeof recorded !== "object") return null;
  const { code, message, title, cause, remediation } = recorded as Record<string, unknown>;
  if (typeof code !== "string" || !code || typeof message !== "string" || !message) return null;
  const text = (value: unknown) => (typeof value === "string" && value ? value : undefined);
  return { code, message, title: text(title), cause: text(cause), remediation: text(remediation) };
}

/**
 * Turn a thrown send failure into user-facing banner text + a code.
 *
 * Keep the runner-unavailable code and any phase-specific detail. Replace
 * only the server's no-context message with friendly copy.
 *
 * A 429 is a rate limiter turning the message away before the session saw it,
 * so it is `throttled` rather than a failure: the text says it wasn't sent and
 * names the `Retry-After` wait, promising none when the limiter sent none. It is
 * short enough for a card headline in a narrow chat column.
 *
 * A refusal the server also recorded as the session's failure (`session_error`)
 * reads as that failure, so its card matches the session's failed-status card.
 */
export function describeSendFailure(err: unknown): {
  message: string;
  code: string;
  throttled?: true;
  recorded?: RecordedSendFailure;
} {
  if (err instanceof ApiError && err.status === 429) {
    const retryAfterMs = err.retryAfterMs ?? 0;
    const next =
      retryAfterMs > 0 ? `in ${formatDuration(Math.ceil(retryAfterMs / 1_000))}` : "shortly";
    return {
      message: `Rate limited: not sent. Try again ${next}.`,
      code: err.code ?? "",
      throttled: true,
    };
  }
  const recorded = err instanceof ApiError ? recordedSendFailure(err) : null;
  if (recorded !== null) return { message: recorded.message, code: recorded.code, recorded };
  if (err instanceof ApiError && err.code === RUNNER_UNAVAILABLE_CODE) {
    const informative = err.message && err.message !== RUNNER_UNAVAILABLE_TERSE_MESSAGE;
    return {
      message: informative
        ? err.message
        : "The runner didn't come online in time. Please try again.",
      code: RUNNER_UNAVAILABLE_CODE,
    };
  }
  if (err instanceof ApiError) {
    return { message: err.message, code: err.code ?? "" };
  }
  return { message: err instanceof Error ? err.message : String(err), code: "" };
}
