// Whether a failed send's error proves the runner never got it.
import { ApiError, HOST_OFFLINE_CODE, SANDBOX_STARTING_CODE } from "@/lib/sessionsApi";

/**
 * True only for an answer the server gives before it forwards the message: a coded 4xx, a
 * host it found offline, or a sandbox still starting. A coded 5xx such as `runner_unavailable`
 * can follow the runner taking it.
 */
export function provesNotDelivered(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.code === null) return false;
  return (
    error.code === HOST_OFFLINE_CODE ||
    error.code === SANDBOX_STARTING_CODE ||
    (error.status >= 400 && error.status < 500)
  );
}
