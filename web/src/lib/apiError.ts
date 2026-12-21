// HTTP error shapes shared by the API clients. Kept free of app imports so
// low-level modules (the `/v1/info` probe, retry pacing) can use them.

import { parseRetryAfterMs } from "./throttleWindow";

// The request is valid but reached a replica without its host tunnel.
// Unlike runner_unavailable, wrong_replica can recover by re-addressing.
export const WRONG_REPLICA_CODE = "wrong_replica";

/** Import-route fields of the AP `error` object, beyond `code` and `message`. */
export interface ApiErrorExtra {
  /** Finer-grained `error.import_code` (e.g. ``host_offline``); null elsewhere. */
  importCode?: string | null;
  /** The server's `error.retryable` hint; null when it sent none. */
  retryable?: boolean | null;
  /** The `error` object's remaining fields (e.g. ``host_name``, ``error_id``). */
  errorFields?: Record<string, unknown>;
}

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
  readonly importCode: string | null;
  readonly retryable: boolean | null;
  readonly errorFields: Readonly<Record<string, unknown>>;
  constructor(
    message: string,
    status: number,
    code: string | null,
    retryAfterMs: number | null = null,
    details: Record<string, unknown> | null = null,
    building: boolean | null = null,
    extra: ApiErrorExtra = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.retryAfterMs = retryAfterMs;
    this.responseDetails = details;
    this.building = building;
    this.importCode = extra.importCode ?? null;
    this.retryable = extra.retryable ?? null;
    this.errorFields = extra.errorFields ?? {};
  }
}

export { parseRetryAfterMs };

// Keys of the AP `error` envelope that ApiError exposes as named fields; the
// rest of the object is passed through as `errorFields`.
const API_ERROR_ENVELOPE_KEYS = new Set([
  "code",
  "message",
  "import_code",
  "retryable",
  "details",
  "building",
]);

// Pydantic prefixes custom-validator messages with the error kind, which reads
// as noise next to the sentence the validator wrote.
const PYDANTIC_MESSAGE_PREFIX_RE = /^(?:Value error|Assertion failed), /;

// Request sections FastAPI puts first in `loc`; they say where, not what.
const VALIDATION_LOC_SECTIONS = new Set(["body", "query", "path", "header", "cookie"]);

// A field path longer than this (deeply nested) is dropped rather than shown.
const MAX_VALIDATION_PATH_CHARS = 32;

/**
 * The first readable message of a FastAPI 422 `detail: [{loc, msg}, ...]`
 * list, prefixed with its field path when that is short (``limit: Input
 * should be less than or equal to 100``). Null when no entry has a message.
 */
export function validationDetailMessage(detail: unknown): string | null {
  if (!Array.isArray(detail)) return null;
  for (const entry of detail) {
    if (entry === null || typeof entry !== "object") continue;
    const { msg, loc } = entry as { msg?: unknown; loc?: unknown };
    if (typeof msg !== "string" || !msg.trim()) continue;
    const text = msg.trim().replace(PYDANTIC_MESSAGE_PREFIX_RE, "");
    const parts = Array.isArray(loc) ? loc.map(String) : [];
    if (parts.length > 0 && VALIDATION_LOC_SECTIONS.has(parts[0])) parts.shift();
    const path = parts.join(".");
    return path && path.length <= MAX_VALIDATION_PATH_CHARS ? `${path}: ${text}` : text;
  }
  return null;
}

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
 *
 * A 422 request-validation list reads as its first message (see
 * {@link validationDetailMessage}); import routes' `import_code` and
 * `retryable` land on the ApiError.
 */
export async function apiErrorFromResponse(res: Response): Promise<ApiError> {
  let message = `${res.status} ${res.statusText}`.trim();
  let code: string | null = null;
  let details: Record<string, unknown> | null = null;
  let building: boolean | null = null;
  let importCode: string | null = null;
  let retryable: boolean | null = null;
  const errorFields: Record<string, unknown> = {};
  try {
    const body = (await res.json()) as {
      error?: {
        code?: string;
        message?: string;
        details?: unknown;
        building?: unknown;
        import_code?: unknown;
        retryable?: unknown;
      };
      detail?: unknown;
      message?: unknown;
      error_code?: unknown;
    };
    if (typeof body.error?.building === "boolean") building = body.error.building;
    if (body.error !== null && typeof body.error === "object") {
      if (typeof body.error.import_code === "string" && body.error.import_code) {
        importCode = body.error.import_code;
      }
      if (typeof body.error.retryable === "boolean") retryable = body.error.retryable;
      for (const [key, value] of Object.entries(body.error)) {
        if (!API_ERROR_ENVELOPE_KEYS.has(key)) errorFields[key] = value;
      }
    }
    // Validation arrays are not a structured error detail.
    const detail =
      body.detail !== null && typeof body.detail === "object" && !Array.isArray(body.detail)
        ? body.detail
        : {};
    // Only a 422 list is a validation error; other statuses keep ignoring it.
    const validationMessage = res.status === 422 ? validationDetailMessage(body.detail) : null;
    if (body.error?.message) message = body.error.message;
    else if (typeof body.detail === "string" && body.detail) message = body.detail;
    else if ("message" in detail && typeof detail.message === "string" && detail.message)
      message = detail.message;
    else if (validationMessage !== null) message = validationMessage;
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
  return new ApiError(message, res.status, code, retryAfterMs, details, building, {
    importCode,
    retryable,
    errorFields,
  });
}
