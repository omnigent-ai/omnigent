/**
 * Typed client for `POST /v1/sessions/{id}/cell-runs`, which runs a Python
 * code block in the session's workspace through the agent's shell tool.
 */

import { authenticatedFetch } from "./identity";
import { isRestartResponse } from "./serverRestart";
import { apiErrorFromResponse } from "./sessionsApi";

export type CellRunStatus = "completed" | "timed_out" | "failed";

/** Outcome of one cell run, as the server reports it. */
export interface CellRunResult {
  status: CellRunStatus;
  /** Interpreter exit code; `null` unless the run completed. */
  exitCode: number | null;
  stdout: string;
  stderr: string;
  stdoutTruncated: boolean;
  stderrTruncated: boolean;
  durationMs: number;
  /** Why a failed run produced no result. */
  error: string | null;
}

interface CellRunWire {
  status: CellRunStatus;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  stdout_truncated: boolean;
  stderr_truncated: boolean;
  duration_ms: number;
  error?: string | null;
}

const MAY_HAVE_RUN =
  "The connection was lost, so the cell may have run. Running it again can repeat its effects.";

/**
 * The run's outcome is unknown: its request or response was lost after the
 * server may have started the code, so a retry can repeat its side effects.
 */
export class CellRunOutcomeUnknownError extends Error {
  constructor(message: string = MAY_HAVE_RUN, options?: ErrorOptions) {
    super(message, options);
    this.name = "CellRunOutcomeUnknownError";
  }
}

/**
 * Run one Python cell. The request stays open while the session's policies
 * wait for an approval, so it resolves only after the run ends.
 *
 * @param sessionId - Session whose workspace runs the code, e.g. "conv_abc123".
 * @param code - Python source exactly as shown in the code block.
 * @throws ApiError when the run is refused (policy, permission, no runner).
 * @throws CellRunOutcomeUnknownError when the request or its response is lost.
 */
export async function runSessionCell(sessionId: string, code: string): Promise<CellRunResult> {
  let res: Response;
  try {
    res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/cell-runs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ language: "python", code }),
    });
  } catch (cause) {
    throw new CellRunOutcomeUnknownError(MAY_HAVE_RUN, { cause });
  }
  if (!res.ok) {
    const error = await apiErrorFromResponse(res);
    // A proxy can cut a long run's request while the server still runs it.
    if (res.status === 502 || res.status === 504 || isRestartResponse(res))
      throw new CellRunOutcomeUnknownError(
        `${error.message} The run may still be in progress, and running it again can repeat its effects.`,
        { cause: error },
      );
    throw error;
  }
  let wire: CellRunWire;
  try {
    wire = (await res.json()) as CellRunWire;
  } catch (cause) {
    // The result never arrived intact, so the run may have happened.
    throw new CellRunOutcomeUnknownError(MAY_HAVE_RUN, { cause });
  }
  return {
    status: wire.status,
    exitCode: wire.exit_code,
    stdout: wire.stdout,
    stderr: wire.stderr,
    stdoutTruncated: wire.stdout_truncated,
    stderrTruncated: wire.stderr_truncated,
    durationMs: wire.duration_ms,
    error: wire.error ?? null,
  };
}
