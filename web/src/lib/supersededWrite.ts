// A write the request layer gave up because a newer write of the same fields replaced it
// while it waited to retry (see `authenticatedFetch`). Callers treat it as nothing having
// failed: the newer write paints and reports for itself.

/**
 * The error a superseded write rejects with.
 *
 * @param landed - Whether its last try went through anyway, so the server holds its value.
 */
export function supersededWriteError(landed = false): DOMException {
  const error = new DOMException("Superseded by a newer write of the same fields", "AbortError");
  return Object.assign(error, { landed });
}

/** Whether a write was given up because a newer write of the same fields replaced it. */
export function isSupersededWrite(error: unknown): boolean {
  return (error as { name?: unknown } | null)?.name === "AbortError";
}

/** Whether a superseded write's last try went through, so the server holds its value. */
export function supersededWriteLanded(error: unknown): boolean {
  return isSupersededWrite(error) && (error as { landed?: unknown }).landed === true;
}
