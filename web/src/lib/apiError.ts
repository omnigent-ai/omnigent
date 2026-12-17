// HTTP error shapes shared by the API clients. Kept free of app imports so
// low-level modules (the `/v1/info` probe, retry pacing) can use them.

import { parseRetryAfterMs } from "./throttleWindow";

// The request is valid but reached a replica without its host tunnel.
// Unlike runner_unavailable, wrong_replica can recover by re-addressing.
export const WRONG_REPLICA_CODE = "wrong_replica";

/**
 * An HTTP error from an AP route, carrying the server's machine-readable
 * `code` so callers can branch on the failure kind (e.g. show a friendly
 * message for ``runner_unavailable``) instead of string-matching the
 * status line.
 *
 * The server's :class:`OmnigentError` serializes as
 * ``{"error": {"code": "...", "message": "..."}}`` (see the FastAPI
 * exception handler in ``server/app.py``); `code` is `null` when the
 * body wasn't in that shape.
 */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  /** The response's `Retry-After`, in milliseconds, when it sent one. */
  readonly retryAfterMs: number | null;
  /** Optional structured data the server sent as `error.details`. */
  readonly responseDetails: Record<string, unknown> | null;
  /** The merged-PR "not calculated" 409's build flag; null when the body has none. */
  readonly building: boolean | null;
  constructor(
    message: string,
    status: number,
    code: string | null,
    retryAfterMs: number | null = null,
    details: Record<string, unknown> | null = null,
    building: boolean | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfterMs = retryAfterMs;
    this.responseDetails = details;
    this.building = building;
  }
}

export { parseRetryAfterMs };

/**
 * Build an {@link ApiError} from a non-OK response, preferring the
 * server's `error.message` / `error.code` over the bare status line.
 * Falls back to ``"<status> <statusText>"`` when the body is missing or
 * not the AP error shape.
 *
 * Routes that raise FastAPI's `HTTPException` directly (the upload route's
 * 415/413, the 501 "not configured" guards) serialize as `{"detail": "…"}`
 * instead, so that shape is read too — otherwise those failures reach the
 * user as a bare status line ("415 ", with statusText empty over HTTP/2)
 * rather than the reason the server actually gave.
 *
 * Databricks-backed stores propagate rejections as a top-level
 * `{"error_code": "…", "message": "…"}` envelope (e.g. a title the
 * workspace storage refuses), so that shape is read as well. A FastAPI
 * structured `detail: {code, message}` envelope is read too.
 */
export async function apiErrorFromResponse(res: Response): Promise<ApiError> {
  let message = `${res.status} ${res.statusText}`.trim();
  let code: string | null = null;
  let details: Record<string, unknown> | null = null;
  let building: boolean | null = null;
  try {
    const body = (await res.json()) as {
      error?: { code?: string; message?: string; details?: unknown; building?: unknown };
      detail?: unknown;
      message?: unknown;
      error_code?: unknown;
    };
    if (typeof body.error?.building === "boolean") building = body.error.building;
    // Validation arrays are not a structured error detail.
    const detail =
      body.detail !== null && typeof body.detail === "object" && !Array.isArray(body.detail)
        ? body.detail
        : {};
    if (body.error?.message) message = body.error.message;
    else if (typeof body.detail === "string" && body.detail) message = body.detail;
    else if ("message" in detail && typeof detail.message === "string" && detail.message)
      message = detail.message;
    else if (typeof body.message === "string" && body.message) message = body.message;
    const sentDetails = body.error?.details;
    if (sentDetails !== null && typeof sentDetails === "object" && !Array.isArray(sentDetails))
      details = sentDetails as Record<string, unknown>;
    if (body.error?.code) code = body.error.code;
    else if (typeof body.error_code === "string" && body.error_code) code = body.error_code;
    else if ("code" in detail && typeof detail.code === "string" && detail.code) code = detail.code;
  } catch {
    // Non-JSON / empty body — keep the status-line fallback.
  }
  // `headers` is optional on hand-built Response stand-ins.
  const retryAfterMs = parseRetryAfterMs(res.headers?.get("Retry-After") ?? null);
  return new ApiError(message, res.status, code, retryAfterMs, details, building);
}
