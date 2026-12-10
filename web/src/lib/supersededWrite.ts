// A write the request layer gave up because a newer write of the same fields replaced it
// while it waited to retry (see `authenticatedFetch`). Callers treat it as nothing having
// failed: the newer write paints and reports for itself.

/** The error a superseded write rejects with. */
export function supersededWriteError(): DOMException {
  return new DOMException("Superseded by a newer write of the same fields", "AbortError");
}

/** Whether a write was given up because a newer write of the same fields replaced it. */
export function isSupersededWrite(error: unknown): boolean {
  return (error as { name?: unknown } | null)?.name === "AbortError";
}
